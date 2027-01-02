"""Reads issue and PR facts from GitHub through pilot's `gh` (the App's token; no credential here),
and writes six things there: the verdict, a commit status (`write_verdict`, for verdicts.py),
the operator's review request on a PR that gets a `pr-approve` item (`request_review`, for
pull_requests.py), a re-run of a failed workflow run's failed jobs (`rerun_failed_jobs`, for
pull_requests.py, #3416: the App needs actions: write), Renovate's rebase asked for on its
red PR (`ask_rebase`, for pull_requests.py, #3539: pull requests write), the comment of a
review run that can't post its own (`post_comment`, for runner.py, homelab#4814), and a
merge (`merge`, for merge.py, which reads the one PR again first: `pull_request`).

A full read of a repo is one GraphQL query a page, which costs rate-limit points. So between
full reads the repo is only asked "did anything change?" with conditional REST requests: a
304 is free. The last full read is kept in a cache file and reused until a request says
otherwise, or until it is older than `full_read`: that bound covers a fact the conditional
requests may not see (a sub-issue added to a parent, a commit status, a conflict GitHub had
not computed yet).

The probes: the newest-updated issue or PR (an edit, a push, a merge), the work-doc
directory, the latest workflow runs (a check that concluded does not touch its PR), and the
reviews of each PR awaiting the operator's approval (an open `pr-approve` item): a review
touches neither the PR's `updated_at` nor the issues listing (#3425).

An open dependency PR (Renovate's or Dependabot's) costs a REST request more, once per head:
its diff and commits, for the digest-only rule (`digest_only`, `bot_commits`) and the images it
pins (`image_pins`, homelab#3152), and when those
pass, a second for who pushed the head (`_pushed_by`). What it found is kept in the cache with
the PR and reused at the next full read while the head stays.

Every open PR not from a fork has its head's patch ID (`patch_id`, #3520): a dependency PR's
from the diff the digest rule reads, any other's from one REST request per head. The cache
keeps the IDs of a PR's head and of every head its review items name (`reviewed_heads`), each
with the base branch it was read against (#3541), and a full read asks for any it lacks, a
lost cache included: an old head's diff from the merge base is what it always was, on the
same base branch. A PR retargeted to another base has its cached IDs dropped. So a review's
pass carries over a rebase that leaves the change as it was (verdicts.carried), a bot's
rebase after a merge to trunk included.

A PR's query has its first 100 changed files. A Docs index PR with more has the rest read too,
a GraphQL query a hundred files (`_read_files`, homelab#4874): no review run reads it, so its
rule has to see every file. Any other PR's list stays cut, and `files_complete` says so.

The satellite chain (#3477) has three reads of its own, asked one at a time and not cached
here (chain.py's `read` keeps what can't change): whether one commit includes another
(`includes`), how the build of a merge commit went (`build`), and a digest PR's files with
their patches (`pr_files`).

Every repo has its branches read too, at each full read (homelab#4202, homelab#4338): every
branch with its tip, by REST, a hundred a request; and for each branch named for an open
issue (`NAMED_BRANCH`) that no open PR has as its head, the heads of the closed and merged
PRs from it, one request a branch. That is what scripts/backlog-queue.py's
`claim_branches` reads to tell a branch that claims an issue from a leftover. Nothing here
applies the rule. A failed request is a note on the read, and the rest of the read stands.
Between full reads the branches are the cache's, like the rest: a push to a branch without
a PR moves no probe, so `full_read` bounds how late it is seen. A repo whose issues are not
read doesn't know which issues are open, so its read only lists the branches, and
`settle_branches` asks for the closed heads once the pass has read the issues.

The tick reads the repos side by side, one thread a repo, so `read` may run in several
threads at once: the counters and the cache file are changed under a lock.
"""

import hashlib
import json
import re
import subprocess
import threading
import urllib.parse
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import Repo

# Bumped when the query's shape changes, or the cache's (11: each patch ID kept with its base
# and read again under `patch_id`'s rule of #3541; 12: an issue's `editor`, #3843; 13: the
# base's tip and the check runs' starts, #3539; 14: the branches, homelab#4202; 15: when a
# PR was opened, homelab#4104; 16: every repo's branches and an issue's parent,
# homelab#4338; 17: when a head was committed, homelab#3662), so an older cache is read again in full.
CACHE_VERSION = 17
# The orchestrator's own verdict (build step 4) is not a CI check.
VERDICT_CONTEXT = "pipeline/review"
# GitHub's limit on a commit status's description.
VERDICT_DESCRIPTION_MAX = 140

QUERY = """
query($owner: String!, $name: String!, $since: DateTime!, $cursor: String, $tree: String!,
      $issues: Boolean!, $prs: Boolean!) {
  rateLimit { cost remaining }
  repository(owner: $owner, name: $name) {
    open: issues(states: OPEN, first: 100, after: $cursor,
                 orderBy: {field: CREATED_AT, direction: ASC}) @include(if: $issues) {
      pageInfo { hasNextPage endCursor }
      nodes { ...facts }
    }
    closed: issues(states: CLOSED, first: 100, filterBy: {since: $since},
                   orderBy: {field: UPDATED_AT, direction: DESC}) @include(if: $issues) {
      pageInfo { hasNextPage }
      nodes { ...facts }
    }
    workDocs: object(expression: $tree) @include(if: $issues) {
      ... on Tree { entries { name oid type } }
    }
    openPrs: pullRequests(states: OPEN, first: 100,
                          orderBy: {field: CREATED_AT, direction: ASC}) @include(if: $prs) {
      pageInfo { hasNextPage }
      nodes { ...pr ...head }
    }
    donePrs: pullRequests(states: [MERGED, CLOSED], first: 50,
                          orderBy: {field: UPDATED_AT, direction: DESC}) @include(if: $prs) {
      nodes { ...pr }
    }
    codeowners: object(expression: "HEAD:.github/CODEOWNERS") @include(if: $prs) {
      ... on Blob { text }
    }
  }
}
fragment facts on Issue {
  number title body state closedAt createdAt
  author { __typename login }
  editor { __typename login }
  labels(first: 30) { nodes { name } }
  parent { number repository { nameWithOwner } }
  subIssues(first: 100) { nodes { number state closedAt repository { nameWithOwner } } }
  timelineItems(itemTypes: [REOPENED_EVENT], last: 1) {
    nodes { ... on ReopenedEvent { createdAt } }
  }
}
"""

# What is read of every PR, and what only an open one has (`head`). Shared by the repo's
# read and the one-PR read, so both parse into the same PullRequest.
PR_FRAGMENTS = """
fragment pr on PullRequest {
  number state title body baseRefName headRefName headRefOid isCrossRepository createdAt mergedAt closedAt
  author { __typename login }
  labels(first: 20) { nodes { name } }
  mergeCommit { oid }
  files(first: 100) { totalCount nodes { path changeType } }
  closingIssuesReferences(first: 10) { nodes { number repository { nameWithOwner } } }
}
fragment head on PullRequest {
  isDraft mergeable
  baseRef { target { oid ... on Commit { committedDate } } }
  latestOpinionatedReviews(first: 10) {
    nodes { state author { login } commit { oid } }
  }
  dismissals: timelineItems(last: 10, itemTypes: [REVIEW_DISMISSED_EVENT]) {
    nodes { ... on ReviewDismissedEvent { actor { login } previousReviewState review { author { login } commit { oid } } } }
  }
  commits(last: 1) { nodes { commit { committedDate statusCheckRollup {
    contexts(first: 50) {
      totalCount
      nodes {
        __typename
        ... on CheckRun { status conclusion startedAt completedAt }
        ... on StatusContext { context state description createdAt }
      }
    }
  } } } }
}
"""

# One PR, asked for now: the merge script's read (merge.py).
PR_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  rateLimit { cost remaining }
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) { ...pr ...head }
  }
}
"""

# The issue that one is a sub-issue of, for a run's kit (`_parent`).
PARENT_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issueOrPullRequest(number: $number) {
      ... on Issue { parent { number repository { nameWithOwner } } }
    }
  }
}
"""

# A repo's merged PRs, newest change first, a page at a time: the invariant checker's read
# (`GitHub.merged`, for invariants.py), with what an open PR's head has.
MERGED_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  rateLimit { cost remaining }
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, first: 50, after: $cursor,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { updatedAt ...pr ...head }
    }
  }
}
"""
# At most this many pages of it are read: past them the read says it is cut.
MERGED_PAGES = 10

# One PR's changed files, a page at a time, for a PR whose first hundred are not all of them
# (`GitHub._read_files`), with the head they are of.
FILES_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  rateLimit { cost remaining }
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      files(first: 100, after: $cursor) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes { path changeType }
      }
    }
  }
}
"""
# At most this many pages of it are read: a larger PR keeps its cut list.
FILE_PAGES = 20
# The App whose PRs have their files read past the first hundred (homelab#4874): the Docs index
# rule needs every one of them (verdicts.mechanical), and no review run reads such a PR.
DOCS_INDEX_AUTHOR = "app/sometimeskind-docs-index"

# A dependency PR is one by these authors (docs/README.md, the Dependency PRs row): only
# theirs have their diff read for the digest-only rule (verdicts.mechanical).
RENOVATE, DEPENDABOT = "app/renovate", "app/dependabot"
DEPENDENCY_AUTHORS = frozenset({RENOVATE, DEPENDABOT})
# How Renovate is asked to rebase its PR (`ask_rebase`, #3539): the rebase box in its PR
# body, ticked.
_REBASE_BOX = re.compile(r"\[ \](\s*<!-- rebase-check -->)")
_REBASE_TICKED = re.compile(r"\[[xX]\]\s*<!-- rebase-check -->")
# An image digest pinned on a reference, the one value a digest-only line may change.
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}")
# The same with the reference it is pinned on: what stands before the `@` in a manifest.
_PIN = re.compile(r"([^\s\"'@]*)@(sha256:[0-9a-f]{64})")
# Bumped whenever `digest_only`, `bot_commits`, `version_lines`, `image_pins` or the pusher check changes,
# so a head's cached answer under an older rule is read again.
DIGEST_RULE = 4
# `_pushed_by`'s answer when the branch's newest push is another commit than the head the
# query read (#3402). Not a login: GitHub's have no angle brackets.
OVERTAKEN = "<overtaken>"
# How long a head may stay unsettled from its first sighting: an activity record that never
# matches it is then read as before #3402, not digest-only, so no PR waits for good.
UNSETTLED_FOR = timedelta(minutes=10)
# How many dependency PRs' new heads a full read asks about at once (#3352).
DIGEST_WORKERS = 6
# The compare API lists at most this many files: a full list is not known to be all of them.
_FILES_PAGE = 300
# The key `_mark_digest` leaves on a dependency PR's node for `_patch_ids`: whether its compare
# was read, and the head's patch ID from it (#3520). Taken off the node before it is cached.
_HEAD_PATCH = "headPatchId"
# The revert rule (#3001, "Dependency and bot PRs"): a dependency PR that puts back a version
# a revert merged in this window took out gets a `decision` item, not a review. The revert is
# found by its body's `Reverts #<n>` (GitHub's revert button writes `Reverts <repo>#<n>`), and
# what it took out is read from the reverted PR's diff, never from a title.
REVERT_WINDOW = timedelta(days=30)
_REVERTS = re.compile(r"\breverts\s+(?:([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}))?#([0-9]+)\b", re.IGNORECASE)
# A line that names a version: a dotted number. A line without one (a brace, a key) says
# nothing about what was bumped.
_VERSION_IN_LINE = re.compile(r"[0-9]+\.[0-9]+")

# The satellite chain's reads (#3477, `GitHub.build`): how a merge's image build went.
BUILT, BUILDING, BUILD_FAILED, NO_BUILD = "built", "building", "failed", "none"
# A full commit SHA, the only ref the chain's reads put in a request's path.
_COMMIT = re.compile(r"[0-9a-f]{40}")

# The conclusions of a workflow run that a re-run may turn green (#3416). A cancelled run was
# stopped on purpose (a newer push, a concurrency group), and a startup failure is the workflow
# file's own, which a re-run repeats.
RERUN_CONCLUSIONS = ("failure", "timed_out")

# The issues a PR body names after a closing keyword or `Refs`, outside code. The same
# grammar as scripts/backlog-queue.py (body_refs): keep the two in step.
_KEYWORD = r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?)\b:?\s+"
_CODE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)

# A branch named for an issue, `<letters>/<N>-...`: scripts/backlog-queue.py's NAMED_BRANCH
# (homelab#4202). Keep the two in step.
NAMED_BRANCH = re.compile(r"^[A-Za-z]+/(\d+)-")
# The branches are listed a hundred a request, at most this many requests a full read: past
# that the rest are left out, and the read says so.
BRANCH_PAGES = 10

Run = Callable[[list[str]], subprocess.CompletedProcess]


class GitHubError(RuntimeError):
    pass


@dataclass(frozen=True)
class Issue:
    repo: str
    number: int
    title: str
    body: str
    is_open: bool
    # A user's login, a bot's as app/<login>, "" for a deleted account.
    author: str
    labels: frozenset[str]
    sub_issues: tuple[str, ...]
    # (file name, blob SHA) of each `<number>-*.md` in the repo's work-doc directory.
    work_docs: tuple[tuple[str, str], ...]
    closed_at: datetime | None
    reopened_at: datetime | None
    # When it was opened: an unhealthy bump's hold dates from it (`pull_requests.hold_nudges`).
    created_at: datetime | None = None
    # The sub-issues GitHub shows closed, as (`owner/repo#number`, when it closed): a close
    # after the parent's last assessment began wakes the parent (#3480). Not in the hash.
    closed_sub_issues: tuple[tuple[str, datetime], ...] = ()
    # Who edited the body last, as `author` (GitHub's `editor`); "" when nobody has since it
    # was opened. An assess run's own `Intent revised` line is the App's (#3843). Not in the hash.
    editor: str = ""
    # The issue it is a sub-issue of, open or not, as `owner/repo#number`; "" when it has none
    # (homelab#4338). Not in the hash.
    parent: str = ""


@dataclass(frozen=True)
class PullRequest:
    repo: str
    number: int
    # "open", "merged" or "closed" (closed unmerged).
    state: str
    is_draft: bool
    # As Issue.author.
    author: str
    from_fork: bool
    head_ref: str
    head_sha: str
    # GitHub reports a conflict with the base. False while GitHub has not computed it.
    conflicting: bool
    # The checks on the head: "green", "failed", "pending" or "none" (no check at all).
    checks: str
    # The logins whose latest review approves the head commit.
    approved_by: frozenset[str]
    # The changed paths, and whether that is all of them (the read takes the first 100, and a
    # Docs index PR's rest: `GitHub._read_files`).
    files: tuple[str, ...]
    files_complete: bool
    # The numbers of the issues it references, in the repo whose issues are assessed: those
    # its body names first, in its order (`_referenced`).
    issues: tuple[int, ...]
    merged_at: datetime | None
    closed_at: datetime | None
    merge_sha: str | None
    # The verdict on the head, as this read saw it: the state of the `pipeline/review`
    # status ("success", "failure", "pending" or "error"), None when the head has none.
    # An open PR's only. A status touches nothing the probes watch, so a read from the
    # cache may be up to `full_read` behind: `GitHub.verdict` asks for the commit itself.
    verdict: str | None = None
    # That status's description: a `pending` verdict's says whether the review is queued or
    # running (verdicts.py), so a change of it alone is a new status.
    verdict_description: str | None = None
    # GitHub had not computed whether the head conflicts when this was read, so
    # `conflicting` says nothing yet. The merge script waits for the answer.
    conflict_unknown: bool = False
    # A file was renamed or copied: the read has only its new path, so `files` doesn't say
    # everything the PR touches (#3325's docs rules refuse such a PR).
    files_moved: bool = False
    # The read asked GitHub for the files past the first 100 and did not get them all for this
    # head (homelab#4874): `files` is cut, and the tripwire leaves a success on a Docs index PR
    # alone until the next full read asks again. False for a PR whose rest is not asked for.
    files_unread: bool = False
    # Every changed line of the diff differs from the line it replaces only in its
    # `@sha256:` value (`digest_only`), and every commit on the branch is the bot's own
    # (`bot_commits`). Read for an open dependency PR's head only, and False
    # for every other PR and while GitHub did not give the diff (#3001).
    digest_only: bool = False
    # A dependency PR's update type is read from these (dependencies.update_type): Renovate's
    # `update:<type>` label, Dependabot's title. Never the body.
    title: str = ""
    labels: frozenset[str] = frozenset()
    # While `checks` is "failed": when the head went red, the earliest completion of a check
    # failing on it now (a status's creation). None otherwise, and when GitHub gave no time.
    failed_since: datetime | None = None
    # An open PR's base branch now: the commit at its tip. None when GitHub gave none.
    base_sha: str | None = None
    # While `checks` is "failed": the base's tip was committed after every check failing on
    # the head now began (`_base_moved`, #3539), so none of them can have tested it: a
    # `pull_request` run tests the head merged into the base as it was when the run was made.
    # A re-run started after the base moved counts as having seen it (it hasn't: it keeps
    # its first merge), so the rule errs towards asking for nothing. False otherwise, and
    # when GitHub gave no time.
    base_moved: bool = False
    # A dependency PR whose added lines put back a version a revert merged within
    # `REVERT_WINDOW` took out: that revert's number (the revert rule). None otherwise, and
    # when its diff was not read.
    reverted_by: int | None = None
    # Whose approval of this head was dismissed (#3372), from GitHub's ReviewDismissedEvent:
    # the review was APPROVED and on this commit, whoever dismissed it (homelab#4737).
    # latestOpinionatedReviews drops a dismissed review. The verdict writer's
    # evidence that the approval's success was the factory's, which a status can't forge.
    approval_withdrawn_by: frozenset[str] = frozenset()
    # The branch's newest push is not the head the query read (#3402): a push landed during
    # the read, or GitHub has not recorded the head's own push yet. The digest-only rule
    # could not be judged, so the pass leaves the PR alone and the next read asks again.
    head_unsettled: bool = False
    # The patch IDs of this head and the PR's earlier ones, as (SHA, ID) pairs (`patch_id`,
    # #3520); an ID is None for a head whose diff has none. An open PR's only, and not a
    # dependency PR's or a fork's. A head missing here was not read yet.
    patch_ids: tuple[tuple[str, str | None], ...] = ()
    # The read asked GitHub for the patch ID of this head or of a head a review item names,
    # and got no answer: the tripwire leaves a success it can't back alone until the next
    # full read asks again.
    patch_ids_unread: bool = False
    # The PR's base branch, by name (`baseRefName`), as this read saw it.
    base_ref: str = ""
    # The base branch each of `patch_ids` was read against, as (SHA, name) pairs (#3541): a
    # pass carries only between heads read on `base_ref` (verdicts.carried).
    patch_bases: tuple[tuple[str, str], ...] = ()
    # The image references a dependency PR's diff adds with a digest, as (reference, digest)
    # (`image_pins`, homelab#3152). From the same diff as `digest_only`.
    image_pins: tuple[tuple[str, str], ...] = ()
    # What attestations.py knows of them, not GitHub's read: the digests whose attestation
    # verified, as `<image>@<digest>`, and since when one of this PR's has not.
    attested: frozenset[str] = frozenset()
    unverified_since: datetime | None = None
    # When the PR was opened. None when GitHub gave no time.
    created_at: datetime | None = None
    # When the head was committed, which is not when it was pushed: the orphaned sweep's
    # clock (orphan_prs.py). An open PR's only, and None when GitHub gave no time.
    head_committed_at: datetime | None = None


@dataclass(frozen=True)
class Branch:
    """A branch of a repo, as its last full read saw it (homelab#4202)."""

    name: str
    # The commit at its tip.
    sha: str
    # The issue its name is for (`NAMED_BRANCH`), open or not; None for a name of another shape.
    issue: int | None = None
    # The head SHAs of the PRs from it GitHub lists as closed, merged ones included: read only
    # for a branch that could claim an open issue (named for one, and no open PR, a fork's
    # included, has a head of its name). None for any other branch, when that request failed
    # (the read has a note then), and in a repo whose issues are not read until
    # `GitHub.settle_branches` asked.
    closed_heads: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Comment:
    """A comment on an issue (`GitHub.issue_comments`)."""

    # As Issue.author.
    author: str
    body: str
    # When it was written, as GitHub gives it; "" when it gave none.
    created_at: str
    # Its link; "" when GitHub gave none.
    url: str


# A read's note when its closed issues are cut: an issue missing from it may still be
# inside the window (reconciler.decide's `cut`, #3238).
CLOSED_CUT = "over 100 closed issues in the window: the oldest are left out"


@dataclass
class Read:
    issues: list[Issue]
    # "full" or "cache"
    source: str
    notes: list[str] = field(default_factory=list)
    prs: list[PullRequest] = field(default_factory=list)
    # The repo's .github/CODEOWNERS on its default branch, "" when it has none.
    codeowners: str = ""
    # The repo's branches (homelab#4202). None when the list could not be read (the read has a
    # note then).
    branches: tuple[Branch, ...] | None = None


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=40, check=False)


def issue_closed(repo: str, number: int, run: Run = _run) -> bool | None:
    """Whether the issue is closed. None when GitHub did not say: nothing is removed on that."""
    done = run(["issue", "view", str(number), "--repo", repo, "--json", "state"])
    if done.returncode != 0:
        return None
    try:
        state = json.loads(done.stdout).get("state")
    except (ValueError, AttributeError):
        return None
    return {"CLOSED": True, "OPEN": False}.get(str(state).upper())


def pr_branch(repo: str, number: int, run: Run = _run) -> str | None:
    """The head branch of a pull request of this repository itself. None for a fork's, and
    when GitHub did not say."""
    done = run(["pr", "view", str(number), "--repo", repo, "--json", "headRefName,isCrossRepository"])
    if done.returncode != 0:
        return None
    try:
        found = json.loads(done.stdout)
        return None if found.get("isCrossRepository") else str(found["headRefName"])
    except (ValueError, AttributeError, KeyError):
        return None


def pr_author(repo: str, number: int, run: Run = _run) -> str | None:
    """A pull request's author as `gh` names it (`app/renovate` for an App, as
    DEPENDENCY_AUTHORS has them), or None when GitHub did not say."""
    done = run(["pr", "view", str(number), "--repo", repo, "--json", "author"])
    if done.returncode != 0:
        return None
    try:
        login = json.loads(done.stdout)["author"]["login"]
    except (ValueError, KeyError, TypeError):
        return None
    return login if isinstance(login, str) else None


def pr_lines(repo: str, number: int, run: Run = _run) -> int | None:
    """A pull request's changed lines, additions plus deletions as GitHub counts them (#3429),
    or None when GitHub did not say."""
    done = run(["pr", "view", str(number), "--repo", repo, "--json", "additions,deletions"])
    if done.returncode != 0:
        return None
    try:
        found = json.loads(done.stdout)
        additions, deletions = found["additions"], found["deletions"]
    except (ValueError, KeyError, TypeError):
        return None
    # bool is an int in Python: a flag where a count belongs is not one.
    if any(type(count) is not int or count < 0 for count in (additions, deletions)):
        return None
    return additions + deletions


def post_comment(repo: str, number: int, text: str, run: Run = _run) -> int:
    """Comment on a pull request as whoever `gh` is (on pilot the App), and answer the comment's
    ID: what the runner does for a review run that can't post its own (homelab#4814). Raises
    with GitHub's message when it was not taken. `-f` sends the text as it is, whatever it
    starts with."""
    done = run(["api", "-X", "POST", f"repos/{repo}/issues/{number}/comments", "-f", f"body={text}"])
    if done.returncode != 0:
        raise GitHubError(f"{repo}#{number} comment: {done.stderr.strip()[:200]}")
    try:
        posted = json.loads(done.stdout)["id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise GitHubError(f"{repo}#{number} comment: no ID in the answer") from exc
    if type(posted) is not int:
        raise GitHubError(f"{repo}#{number} comment: no ID in the answer")
    return posted


@dataclass(frozen=True)
class Merge:
    """A merged pull request as a deploy check's start reads it (#3657): when it merged, its
    changed paths, and whether those are all of them (gh gives the first 100)."""

    merged_at: datetime
    files: tuple[str, ...]
    files_complete: bool


def pr_merge(repo: str, number: int, run: Run = _run) -> Merge | None:
    """A merged pull request's merge time and paths, or None when it is not merged or GitHub
    did not say."""
    done = run(["pr", "view", str(number), "--repo", repo, "--json", "mergedAt,files,changedFiles"])
    if done.returncode != 0:
        return None
    try:
        found = json.loads(done.stdout)
        merged_at = datetime.fromisoformat(found["mergedAt"])
        files = tuple(entry["path"] for entry in found["files"])
        total = found["changedFiles"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if merged_at.tzinfo is None or type(total) is not int or not all(isinstance(path, str) for path in files):
        return None
    return Merge(merged_at, files, len(files) >= total)


def _time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


def _login(author: dict | None) -> str:
    author = author or {}
    login = author.get("login", "")
    return f"app/{login}" if author.get("__typename") == "Bot" else login


def _issue(repo: str, node: dict, docs: list[dict]) -> Issue:
    prefix = f"{node['number']}-"
    reopened = [n.get("createdAt") for n in node["timelineItems"]["nodes"] if n]
    parent = node.get("parent")
    return Issue(
        repo=repo,
        number=node["number"],
        title=node["title"],
        body=node["body"] or "",
        is_open=node["state"] == "OPEN",
        author=_login(node.get("author")),
        labels=frozenset(label["name"] for label in node["labels"]["nodes"]),
        sub_issues=tuple(
            f"{sub['repository']['nameWithOwner']}#{sub['number']}"
            for sub in node["subIssues"]["nodes"]
        ),
        work_docs=tuple(
            (doc["name"], doc["oid"])
            for doc in docs
            if doc["type"] == "blob" and doc["name"].startswith(prefix) and doc["name"].endswith(".md")
        ),
        closed_at=_time(node.get("closedAt")),
        reopened_at=_time(reopened[0]) if reopened else None,
        created_at=_time(node.get("createdAt")),
        closed_sub_issues=tuple(
            (f"{sub['repository']['nameWithOwner']}#{sub['number']}", _time(sub["closedAt"]))
            for sub in node["subIssues"]["nodes"]
            if sub.get("state") == "CLOSED" and sub.get("closedAt")
        ),
        editor=_login(node.get("editor")),
        parent=f"{parent['repository']['nameWithOwner']}#{parent['number']}" if parent else "",
    )


def body_refs(body: str | None, repo: str, issue_repo: str) -> list[int]:
    """The issues of `issue_repo` that a PR body in `repo` names after a keyword, each once,
    first mention first.

    In the issue repo itself a bare `#12` counts; anywhere else the reference must name the
    repo (`homelab#12` or `owner/homelab#12`), since a bare number is that repo's own.
    """
    owner, name = issue_repo.split("/")
    if repo == issue_repo:
        ref = rf"(?:{re.escape(owner)}/{re.escape(name)})?#(\d+)"
    else:
        ref = rf"(?:{re.escape(owner)}/)?{re.escape(name)}#(\d+)"
    lists = re.compile(rf"{_KEYWORD}((?:{ref})(?:(?:\s*,\s*|\s+and\s+)(?:{ref}))*)", re.IGNORECASE)
    one = re.compile(ref, re.IGNORECASE)
    text = _CODE.sub(" ", body or "")
    return list(dict.fromkeys(int(number) for found in lists.finditer(text) for number in one.findall(found.group(1))))


def names_chunk(body: str | None, chunk: int, parent: int) -> bool:
    """Whether an issue's body has the line `Chunk <chunk> of #<parent>.` with nothing else on
    it: how the assess role marks the sub-issue it files for a chunk of a parent's Order list
    (roles/assess/AGENTS.md, "A parent with an Order list")."""
    line = f"Chunk {chunk} of #{parent}."
    return any(one.strip() == line for one in (body or "").splitlines())


def _referenced(body: str | None, closing: Collection[int], repo: str, issue_repo: str) -> list[int]:
    """The issues a PR references, in the order every cap and every "first issue" takes them
    (homelab#4588): those its body names after a keyword, first mention first, then those of
    GitHub's closing references (`closing`) that it does not name so, by number. A PR's own
    issue opens its body, and is usually newer, so higher, than the others it mentions."""
    return list(dict.fromkeys([*body_refs(body, repo, issue_repo), *sorted(closing)]))


def _checks(node: dict) -> str:
    commits = (node.get("commits") or {}).get("nodes") or []
    rollup = commits[0]["commit"].get("statusCheckRollup") if commits else None
    contexts = (rollup or {}).get("contexts") or {"totalCount": 0, "nodes": []}
    states = set()
    for context in contexts["nodes"]:
        if context["__typename"] == "StatusContext":
            if context["context"] == VERDICT_CONTEXT:
                continue
            state = context["state"]
            states.add("green" if state == "SUCCESS" else "pending" if state in ("PENDING", "EXPECTED") else "failed")
        elif context.get("status") != "COMPLETED":
            states.add("pending")
        else:
            states.add("green" if context.get("conclusion") in ("SUCCESS", "NEUTRAL", "SKIPPED") else "failed")
    if "failed" in states:
        return "failed"
    # Checks beyond the first 50 were not read: not green until they are.
    if "pending" in states or contexts["totalCount"] > len(contexts["nodes"]):
        return "pending"
    return "green" if states else "none"


def _failing(node: dict) -> list[dict]:
    """The checks and statuses failing on the head now, the verdict's status left out."""
    commits = (node.get("commits") or {}).get("nodes") or []
    rollup = commits[0]["commit"].get("statusCheckRollup") if commits else None
    found = []
    for context in ((rollup or {}).get("contexts") or {}).get("nodes") or []:
        if context["__typename"] == "StatusContext":
            failed = context["context"] != VERDICT_CONTEXT and context["state"] in ("FAILURE", "ERROR")
        else:
            failed = context.get("status") == "COMPLETED" and context.get("conclusion") not in ("SUCCESS", "NEUTRAL", "SKIPPED")
        if failed:
            found.append(context)
    return found


def _failed_since(node: dict) -> datetime | None:
    """The earliest time a check failing on the head now completed (a status: was created),
    the verdict's status left out. None when none fails or GitHub gave no time."""
    times = []
    for context in _failing(node):
        at = context.get("createdAt") if context["__typename"] == "StatusContext" else context.get("completedAt")
        if at:
            times.append(datetime.fromisoformat(at))
    return min(times, default=None)


def _base_moved(node: dict) -> bool:
    """The base's tip was committed after every check failing on the head now began (#3539):
    a check run's start (its completion when GitHub gave no start), a status's creation,
    which comes after the start of whatever wrote it. False when none fails, and when a time
    is missing: then nothing says the base moved."""
    committed = ((node.get("baseRef") or {}).get("target") or {}).get("committedDate")
    failing = _failing(node)
    if not committed or not failing:
        return False
    began = []
    for context in failing:
        if context["__typename"] == "StatusContext":
            at = context.get("createdAt")
        else:
            at = context.get("startedAt") or context.get("completedAt")
        if not at:
            return False
        began.append(datetime.fromisoformat(at))
    return datetime.fromisoformat(committed) > max(began)


def _verdict(node: dict) -> dict | None:
    """The head's `pipeline/review` status as the rollup gives it, or None."""
    commits = (node.get("commits") or {}).get("nodes") or []
    rollup = commits[0]["commit"].get("statusCheckRollup") if commits else None
    for context in ((rollup or {}).get("contexts") or {}).get("nodes") or []:
        if context["__typename"] == "StatusContext" and context["context"] == VERDICT_CONTEXT:
            return context
    return None


def _withdrawn(dismissals: list[dict], head: str) -> set[str]:
    """Whose approval of this head was dismissed, whoever dismissed it (#3372, homelab#4737):
    its author, or GitHub when the PR's base changed (a stacked PR whose lower PR merged),
    with whoever merged that one as the actor. The review itself shows that its author
    approved this head. A dismissal of a review that asked for changes, or by a push (the
    review is on the commit before), counts for nothing."""
    found = set()
    for event in dismissals:
        review = event.get("review") or {}
        author = (review.get("author") or {}).get("login", "")
        if event.get("previousReviewState") == "APPROVED" and (review.get("commit") or {}).get("oid") == head and author:
            found.add(author)
    return found


def _head_committed(node: dict) -> datetime | None:
    commits = (node.get("commits") or {}).get("nodes") or []
    return _time((commits[-1].get("commit") or {}).get("committedDate")) if commits else None


def _pr(repo: str, node: dict, issue_repo: str) -> PullRequest:
    head = node["headRefOid"]
    closing = [
        linked["number"]
        for linked in (node.get("closingIssuesReferences") or {}).get("nodes") or []
        if linked["repository"]["nameWithOwner"] == issue_repo
    ]
    reviews = (node.get("latestOpinionatedReviews") or {}).get("nodes") or []
    dismissals = (node.get("dismissals") or {}).get("nodes") or []
    files = node["files"] or {"totalCount": 0, "nodes": []}
    verdict = _verdict(node) or {}
    return PullRequest(
        repo=repo,
        number=node["number"],
        state={"OPEN": "open", "MERGED": "merged"}.get(node["state"], "closed"),
        is_draft=bool(node.get("isDraft")),
        author=_login(node.get("author")),
        from_fork=bool(node.get("isCrossRepository")),
        head_ref=node["headRefName"],
        head_sha=head,
        base_ref=node.get("baseRefName") or "",
        conflicting=node.get("mergeable") == "CONFLICTING",
        checks=_checks(node),
        approved_by=frozenset(
            (review.get("author") or {}).get("login", "")
            for review in reviews
            if review["state"] == "APPROVED" and (review.get("commit") or {}).get("oid") == head
        ),
        approval_withdrawn_by=frozenset(_withdrawn(dismissals, head)),
        files=tuple(entry["path"] for entry in files["nodes"]),
        files_complete=files["totalCount"] <= len(files["nodes"]),
        issues=tuple(_referenced(node.get("body"), closing, repo, issue_repo)),
        merged_at=_time(node.get("mergedAt")),
        closed_at=_time(node.get("closedAt")),
        merge_sha=(node.get("mergeCommit") or {}).get("oid"),
        verdict=verdict["state"].lower() if verdict else None,
        verdict_description=verdict.get("description"),
        conflict_unknown=node.get("mergeable") == "UNKNOWN",
        files_moved=any(entry.get("changeType") in ("RENAMED", "COPIED") for entry in files["nodes"]),
        files_unread=node.get("filesUnread") is True,
        digest_only=node.get("digestOnly") is True,
        image_pins=tuple((reference, digest) for reference, digest in node.get("imagePins") or ()),
        head_unsettled=node.get("headUnsettled") is True,
        title=node.get("title") or "",
        labels=frozenset(label["name"] for label in (node.get("labels") or {}).get("nodes") or []),
        failed_since=_failed_since(node),
        base_sha=((node.get("baseRef") or {}).get("target") or {}).get("oid"),
        base_moved=_base_moved(node),
        created_at=_time(node.get("createdAt")),
        head_committed_at=_head_committed(node),
    )


def digest_only(files: list[dict]) -> bool:
    """Whether a PR's files, as REST `compare/<base>...<head>` lists them, change nothing but image
    digests: each file is modified (not added, removed or renamed) and has its patch, and in
    every run of changed lines each removed line has an added line in its place that differs
    from it only in its `@sha256:` values. The strict reading of the design's line-shape rule;
    a Renovate pin (a digest added where there was none) or a tag changed with its digest is
    not digest-only (#3001's open points)."""
    if not files or len(files) >= _FILES_PAGE:
        return False
    for entry in files:
        patch = entry.get("patch")
        if entry.get("status") != "modified" or not patch:
            return False
        removed: list[str] = []
        added: list[str] = []
        # On "\n" only, as git writes a diff: str.splitlines also breaks at \r, \v, \f and
        # other separators, which would read one line of the file as two.
        for line in [*patch.split("\n"), " "]:
            if line.startswith("-"):
                removed.append(line[1:])
            elif line.startswith("+"):
                added.append(line[1:])
            elif line.startswith("\\"):
                # "\ No newline at end of file" belongs to the line before it.
                continue
            else:
                # A context line or a hunk header ends a run of changes.
                if len(removed) != len(added):
                    return False
                for old, new in zip(removed, added):
                    # The same text around the same number of whole digests, at least one.
                    if not _DIGEST.search(old) or _DIGEST.split(old) != _DIGEST.split(new):
                        return False
                removed, added = [], []
    return True


def image_pins(files: list[dict]) -> list[tuple[str, str]]:
    """Every image reference the added lines pin by digest, as (reference, digest) with its tag:
    the reference is what the line has before the `@`, as it stands (attestations.py reads it)."""
    return sorted({
        (reference, digest)
        for entry in files
        for line in (entry.get("patch") or "").split("\n")
        if line.startswith("+")
        for reference, digest in _PIN.findall(line[1:])
    })


def patch_id(files: list[dict]) -> str | None:
    """The patch ID of a PR's head (#3520), from its files as REST `compare/<base>...<head>`
    lists them, the diff against its merge base: every file's status, old and new name and
    patch, with only the line numbers of each hunk header left out. A rebase onto a moved
    trunk changes those. The function context git writes after a header's second `@@` stays
    in (#3541): `@@ -a,b +c,d @@ def tick():` is hashed as `@@ def tick():`, and a header
    with none as `@@`. So the same hunk text placed in another function, with the same lines
    around it, is another change, while the same hunk in the same function at another line is
    not: a hunk repeated within one function (a list item, a closing brace) can still be
    moved there unseen, since the ID keeps no position. Context lines and whitespace stay in
    (git's `patch-id --verbatim`): indentation is part of a change, and a change around a
    hunk is reviewed again. The ID is of a diff against one base branch: the cache keeps the
    branch's name with it (`GitHub._patch_ids`). None for no file, a list that may be cut
    (`_FILES_PAGE`), or a file GitHub gives no patch for (binary, too large, a rename alone):
    such a head is always reviewed."""
    if not files or len(files) >= _FILES_PAGE:
        return None
    digest = hashlib.sha256()
    for entry in sorted(files, key=lambda entry: str(entry.get("filename"))):
        patch = entry.get("patch")
        if not isinstance(patch, str) or not patch:
            return None
        digest.update(json.dumps([entry.get("status"), entry.get("previous_filename"), entry.get("filename")]).encode() + b"\n")
        # On "\n" only, as git writes a diff (`digest_only`).
        for line in patch.split("\n"):
            digest.update((_hunk_header(line) if line.startswith("@@") else line).encode() + b"\n")
    return digest.hexdigest()


def _hunk_header(line: str) -> str:
    """A hunk header as `patch_id` hashes it: `@@` and the function context git writes after
    the header's second `@@`, without the line numbers between them."""
    end = line.find("@@", 2)
    return "@@" if end < 0 else "@@" + line[end + 2 :]


def _patch_entry(entry: object) -> bool:
    """A cached head's patch ID in its shape since #3541: `[ID or None, base branch]`."""
    return (
        isinstance(entry, list)
        and len(entry) == 2
        and (entry[0] is None or isinstance(entry[0], str))
        and isinstance(entry[1], str)
    )


def _with_patch_ids(pr: PullRequest, heads: dict, unread: bool) -> PullRequest:
    """The PR with the patch IDs `_patch_ids` kept for it, and the bases they were read on."""
    entries = [(sha, entry) for sha, entry in (heads or {}).items() if _patch_entry(entry)]
    return replace(
        pr,
        patch_ids=tuple((sha, entry[0]) for sha, entry in entries),
        patch_bases=tuple((sha, entry[1]) for sha, entry in entries),
        patch_ids_unread=unread,
    )


def _branch(entry: dict) -> Branch:
    """A branch as `GitHub._branches` keeps it in the cache."""
    closed = entry.get("closedHeads")
    return Branch(entry["name"], entry["sha"], entry.get("issue"), None if closed is None else tuple(closed))


def version_lines(files: list[dict]) -> list[list[str]]:
    """The lines a diff adds that name a version, as sorted [path, line] pairs, with every
    image digest taken out and the whitespace collapsed: a version put back with a new
    digest reads the same. `files` as REST lists them (`filename`, `patch`)."""
    found = set()
    for entry in files:
        path, patch = entry.get("filename"), entry.get("patch")
        if not isinstance(path, str) or not isinstance(patch, str):
            continue
        for line in patch.split("\n"):
            if line.startswith("+") and not line.startswith("+++"):
                text = " ".join(_DIGEST.sub("", line[1:]).split())
                if _VERSION_IN_LINE.search(text):
                    found.add((path, text))
    return [list(pair) for pair in sorted(found)]


def reverted_by(lines: list | None, reverts: list[dict], now: datetime) -> int | None:
    """The newest revert merged within `REVERT_WINDOW` that took out one of `lines` (a
    dependency PR's `versionLines`): the same file, the same line but for digests."""
    if not lines:
        return None
    mine = {tuple(pair) for pair in lines if isinstance(pair, list) and len(pair) == 2}
    hits = []
    for revert in reverts:
        merged_at = _time(revert.get("merged_at"))
        if merged_at is None or now - merged_at > REVERT_WINDOW:
            continue
        if mine & {tuple(pair) for pair in revert.get("lines") or [] if isinstance(pair, list) and len(pair) == 2}:
            hits.append((merged_at, revert["number"]))
    return max(hits)[1] if hits else None


def bot_commits(commits: list[dict], total: int | None, author: str) -> bool:
    """Whether every commit between the base and the head, as the compare API lists them, is
    the dependency bot's own: authored by its `<login>[bot]` account, committed through
    GitHub (`web-flow`) and signed by it, as Renovate's and Dependabot's commits are. A PR's
    author says who opened it, not who pushed to its branch since: a commit someone else
    pushed onto a bot's branch (an agent session, a `work` run) breaks this, and the PR is
    reviewed (#3001)."""
    login = f"{author.removeprefix('app/')}[bot]"
    if not commits or total != len(commits):
        return False
    return all(
        (commit.get("author") or {}).get("login") == login
        and (commit.get("committer") or {}).get("login") == "web-flow"
        and ((commit.get("commit") or {}).get("verification") or {}).get("verified") is True
        for commit in commits
    )


# A run's kit holds at most this many issues, each cut at this size: a review reads them all.
KIT_ISSUES_MAX = 5
KIT_ISSUE_BYTES = 256 * 1024


def issue_files(
    repo: str, number: int, issue_repo: str, trusted: frozenset[str] | tuple[str, ...] | list[str], run: Run = _run
) -> dict[str, bytes]:
    """The issues a PR references, as files for a review run's kit: `issues/<number>.md`,
    each with the issue's title, state, body and trusted comments as they are now: a wrap-up
    PR's body links the comment that shows its done-when rows met (homelab#3994).

    Which issues: the same as a deploy-check item's (`body_refs` on the PR body, and
    GitHub's closing references), in the repo whose issues are assessed. When there are more
    than KIT_ISSUES_MAX, the first ones are kept: those the body names after a keyword, first
    mention first, then GitHub's closing references by number (`_referenced`). So the issue
    the body opens with always has its file. An issue opened by anyone but a trusted author gets a file that
    withholds its text: the reviewer measures the change against these files, so they hold
    only what assess would read. A PR that references none gets no file. The parent of each
    one kept has its file too (`kit_issue_files`), over the cap. A failed read raises: the
    run is not started on half its input.
    """

    def gh(args: list[str]) -> dict:
        done = run(args)
        if done.returncode != 0:
            raise GitHubError(f"gh {' '.join(args[:4])}: {done.stderr.strip()[:200]}")
        return json.loads(done.stdout)

    pr = gh(["pr", "view", str(number), "--repo", repo, "--json", "body,closingIssuesReferences"])
    closing = []
    for linked in pr.get("closingIssuesReferences") or []:
        named = linked.get("repository") or {}
        if f"{(named.get('owner') or {}).get('login')}/{named.get('name')}" == issue_repo:
            closing.append(linked["number"])
    return kit_issue_files(issue_repo, _referenced(pr.get("body"), closing, repo, issue_repo)[:KIT_ISSUES_MAX], trusted, run)


def kit_issue_files(
    issue_repo: str, numbers: Collection[int], trusted: frozenset[str] | tuple[str, ...] | list[str], run: Run = _run
) -> dict[str, bytes]:
    """The issues as files for a run's kit, with their trusted comments (`issue_file`), and
    after them the parent of each one that GitHub links as a sub-issue, made the same way
    (homelab#4829): a chunk's issue can rest on text only its parent holds. A parent's own
    parent is not read. A file is named by its number alone, so a parent in another
    repository whose number one of the files has already is left out: `numbers` come first. A
    failed read, of the link or of the parent, raises."""
    files = {}
    for number in numbers:
        files |= issue_file(issue_repo, number, trusted, run, comments=True)
    for number in numbers:
        parent = _parent(issue_repo, number, run)
        if parent is not None and f"issues/{parent[1]}.md" not in files:
            files |= issue_file(*parent, trusted, run, comments=True)
    return files


def _parent(repo: str, number: int, run: Run) -> tuple[str, int] | None:
    """The issue that this one is a sub-issue of, as (repo, number), or None when it has none:
    a pull request's number, which `gh issue view` answers for too, never has. Raises when
    GitHub does not say."""
    owner, name = repo.split("/")
    done = run(["api", "graphql", "-f", f"query={PARENT_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}"])
    if done.returncode != 0:
        raise GitHubError(f"parent of {repo}#{number}: {done.stderr.strip()[:200]}")
    body = json.loads(done.stdout)
    node = ((body.get("data") or {}).get("repository") or {}).get("issueOrPullRequest")
    if body.get("errors") or node is None:
        raise GitHubError(f"parent of {repo}#{number}: {str(body.get('errors') or 'no such issue')[:200]}")
    parent = node.get("parent")
    return (parent["repository"]["nameWithOwner"], parent["number"]) if parent else None


def _issue_comments(repo: str, number: int, run: Run) -> list[dict]:
    """An issue's comments, oldest first, from REST: `gh issue view --json comments` gives a
    bot's login bare, as a person's account of that name would have it."""
    done = run(["api", "--paginate", "--slurp", f"repos/{repo}/issues/{number}/comments?per_page=100"])
    if done.returncode != 0:
        raise GitHubError(f"gh api issues/{number}/comments: {done.stderr.strip()[:200]}")
    return [comment for page in json.loads(done.stdout) for comment in page]


def _rest_login(user: dict | None) -> str:
    """REST's `<slug>[bot]`, which no person's login can be, as `app/<slug>`: how gh and
    [github] trusted_authors spell an App."""
    login = (user or {}).get("login") or ""
    return f"app/{login.removesuffix('[bot]')}" if login.endswith("[bot]") else login


def issue_file(
    issue_repo: str, number: int, trusted: frozenset[str] | tuple[str, ...] | list[str], run: Run = _run, comments: bool = False
) -> dict[str, bytes]:
    """One issue as a file for a run's kit, `issues/<number>.md`: its title, state and body
    as they are now, read as `core`, so the run's own token needs no read of the issue's
    repository. With `comments`, the comments of trusted authors follow, oldest first,
    each under its URL, and the others are counted and withheld. An issue opened by anyone but a trusted author
    gets a file that withholds all of it. A failed read raises."""
    done = run(["issue", "view", str(number), "--repo", issue_repo, "--json", "title,body,state,author"])
    if done.returncode != 0:
        raise GitHubError(f"gh issue view {number} --repo: {done.stderr.strip()[:200]}")
    found = json.loads(done.stdout)
    head = f"# {issue_repo}#{number}"
    # gh spells a bot's login app/<login>, as [github] trusted_authors does.
    if (found.get("author") or {}).get("login") not in trusted:
        text = f"{head}\n\nThis issue was opened by an account the factory does not trust. Its text is withheld.\n"
    else:
        text = f"{head}: {found.get('title') or ''}\n\nState: {str(found.get('state') or '').lower()}\n\n{found.get('body') or ''}\n"
        withheld = 0
        for comment in _issue_comments(issue_repo, number, run) if comments else []:
            login = _rest_login(comment.get("user"))
            if login not in trusted:
                withheld += 1
                continue
            text += f"\n## Comment by {login}, {comment.get('created_at') or ''}, {comment.get('html_url') or ''}\n\n{comment.get('body') or ''}\n"
        if withheld:
            text += f"\n{withheld} comment(s) by accounts the factory does not trust are withheld.\n"
    return {f"issues/{number}.md": text.encode()[:KIT_ISSUE_BYTES]}


@dataclass(frozen=True)
class TrustedComment:
    """A trusted account's comment in an `IssueText`. Its time is read, where a `Comment` has
    GitHub's text for it: one that can't be read fails the read."""

    # As `Issue.author`.
    author: str
    at: datetime
    url: str
    body: str


@dataclass(frozen=True)
class IssueText:
    """An issue as the done-scan judges it (done_scan.py): what trusted accounts wrote there."""

    repo: str
    number: int
    is_open: bool
    # "" when the issue was opened by an account that is not trusted, as `issue_file` withholds it.
    body: str
    # The trusted comments, oldest first.
    comments: tuple[TrustedComment, ...] = ()


def issue_text(repo: str, number: int, trusted: Collection[str], run: Run = _run) -> IssueText:
    """An issue's state, body and trusted comments as they are now: two reads. A number that is
    a pull request's reads as one, closed once it merged. Raises when GitHub does not answer,
    or answers with a state that is none of its own."""
    done = run(["issue", "view", str(number), "--repo", repo, "--json", "body,state,author"])
    if done.returncode != 0:
        raise GitHubError(f"gh issue view {number} --repo {repo}: {done.stderr.strip()[:200]}")
    found = json.loads(done.stdout)
    state = found.get("state")
    if state not in ("OPEN", "CLOSED", "MERGED"):
        raise GitHubError(f"gh issue view {number} --repo {repo}: no state in the answer")
    by_trusted = (found.get("author") or {}).get("login") in trusted
    comments = []
    for comment in _issue_comments(repo, number, run):
        login = _rest_login(comment.get("user"))
        if login in trusted:
            at = datetime.fromisoformat(comment["created_at"])
            comments.append(TrustedComment(login, at, comment.get("html_url") or "", comment.get("body") or ""))
    return IssueText(repo, number, state == "OPEN", (found.get("body") or "") if by_trusted else "", tuple(comments))


class GitHub:
    def __init__(self, cache_path: Path, run: Run = _run) -> None:
        self._path = cache_path
        self._run = run
        # `read` runs in one thread a repo: the counters and the cache change under this.
        self._lock = threading.Lock()
        # What this process spent: REST requests answered 200, GraphQL queries and their points.
        self.rest_calls = 0
        self.rest_unchanged = 0
        self.graphql_calls = 0
        self.graphql_cost = 0
        try:
            self._cache = json.loads(cache_path.read_text())
        except (OSError, ValueError):
            self._cache = {}

    def read(
        self,
        repo: Repo,
        *,
        now: datetime,
        lookback: timedelta,
        full_read: timedelta,
        issue_repo: str,
        awaiting_approval: Collection[int] = (),
        reviewed_heads: Mapping[int, Collection[str]] | None = None,
    ) -> Read:
        """The repo's open PRs and those merged or closed within `lookback`; and, for a repo
        whose issues are assessed, every open issue and the closed ones updated within it.

        `awaiting_approval`: the PRs whose reviews are probed too, so the operator's approval
        makes the read full (#3425). A PR new to it has no ETag yet: its first probe reads the
        repo in full once, since a review before it can't be told from none.

        `reviewed_heads`: the heads each PR's review items name, by number
        (`verdicts.review_heads`), whose patch IDs a full read keeps or asks for (#3520)."""
        cached = self._cache.get(repo.name)
        if cached is not None and cached.get("v") != CACHE_VERSION:
            cached = None
        fresh = (
            cached is not None
            and now - datetime.fromisoformat(cached["read_at"]) < full_read
            # A head the last read left unsettled is asked again, whatever the probes say.
            and not any(node.get("headUnsettled") for node in cached.get("data", {}).get("open_prs", []))
        )
        probes = [
            f"repos/{repo.name}/issues?state=all&sort=updated&direction=desc&per_page=1",
            f"repos/{repo.name}/actions/runs?per_page=20",
        ]
        if repo.issues and repo.work_docs:
            probes.append(f"repos/{repo.name}/contents/{repo.work_docs}")
        # Oldest first, so a new review shows on the first page while a PR has fewer than a
        # hundred; past that, `full_read` bounds it as before.
        probes += [f"repos/{repo.name}/pulls/{number}/reviews?per_page=100" for number in sorted(set(awaiting_approval))]
        etags = {}
        changed = not fresh
        for path in probes:
            # Every probe is sent even after one says "changed": each has an ETag to renew.
            was = cached["etags"].get(path) if fresh else None
            moved, etags[path] = self._probe(path, was)
            changed = changed or moved
        if not changed:
            data, source = cached["data"], "cache"
        else:
            # The ETags were read before the data, so a change in between shows up as
            # "changed" on the next tick instead of being missed.
            data, source = self._full(repo, now - lookback), "full"
            self._read_files(repo.name, data["open_prs"], data["notes"])
            # What the last read found of each head's diff holds while the head does.
            # An answer of another version of the rule is asked again.
            known = {
                node["headRefOid"]: (node["digestOnly"], node["versionLines"], node["imagePins"])
                for node in (cached or {}).get("data", {}).get("open_prs", [])
                if isinstance(node.get("digestOnly"), bool)
                and isinstance(node.get("versionLines"), list)
                and isinstance(node.get("imagePins"), list)
                and node.get("digestRule") == DIGEST_RULE
            }
            unsettled_since = {
                node["headRefOid"]: node["headUnsettledSince"]
                for node in (cached or {}).get("data", {}).get("open_prs", [])
                if isinstance(node.get("headUnsettledSince"), str)
            }
            self._mark_digests(repo.name, data["open_prs"], known, now=now, unsettled_since=unsettled_since, notes=data["notes"])
            data["patchIds"], data["patchIdsUnread"] = self._patch_ids(
                repo.name, data["open_prs"], (cached or {}).get("data", {}).get("patchIds") or {}, reviewed_heads or {}
            )
            data["reverts"] = self._reverts(repo.name, data["open_prs"], now, (cached or {}).get("data", {}).get("reverts"))
            # A repo whose issues are not read has no open issue here: its branches are listed,
            # and `settle_branches` asks for their closed PRs.
            data["branches"] = self._branches(repo.name, data["open"], data["open_prs"], data["notes"])
            with self._lock:
                self._cache[repo.name] = {"v": CACHE_VERSION, "read_at": now.isoformat(), "etags": etags, "data": data}
                self._save()
        since = now - lookback
        reverts = data.get("reverts") or []
        patch_ids, unread = data.get("patchIds") or {}, set(data.get("patchIdsUnread") or ())
        prs = []
        for node in data["open_prs"]:
            pr = _pr(repo.name, node, issue_repo)
            pr = _with_patch_ids(pr, patch_ids.get(str(pr.number)) or {}, str(pr.number) in unread)
            if pr.author in DEPENDENCY_AUTHORS:
                pr = replace(pr, reverted_by=reverted_by(node.get("versionLines"), reverts, now))
            prs.append(pr)
        for node in data["done_prs"]:
            pr = _pr(repo.name, node, issue_repo)
            # The cache may be older than the window's edge: cut it here, at every read.
            if (pr.merged_at or pr.closed_at or since) >= since:
                prs.append(pr)
        branches = data.get("branches")
        return Read(
            [_issue(repo.name, node, data["docs"]) for node in data["open"] + data["closed"]],
            source,
            data["notes"],
            prs,
            data["codeowners"],
            branches=None if branches is None else tuple(_branch(entry) for entry in branches),
        )

    def verdict(self, repo: str, sha: str) -> tuple[str, str] | None:
        """The state and the description of the newest `pipeline/review` status on the commit,
        asked for now: the state is "success", "failure", "pending" or "error"; None when it
        has none. GitHub lists a commit's statuses newest first; the newest hundred are read."""
        done = self._run(["api", f"repos/{repo}/commits/{sha}/statuses?per_page=100"])
        if done.returncode != 0:
            raise GitHubError(f"{repo} statuses of {sha[:12]}: {done.stderr.strip()[:200]}")
        with self._lock:
            self.rest_calls += 1
        return next(
            (
                (status["state"], status.get("description") or "")
                for status in json.loads(done.stdout)
                if status["context"] == VERDICT_CONTEXT
            ),
            None,
        )

    def includes(self, repo: str, commit: str, later: str) -> bool | None:
        """Whether `later` is `commit` or a commit after it in the repo's history: the satellite
        chain's link (#3477), where `later` is the revision label of an image a digest PR pins
        and `commit` a merge. GitHub's compare from `commit` to `later` is `identical` or
        `ahead` then, and `behind` or `diverged` otherwise. None when GitHub did not answer,
        or for anything but two full commit SHAs."""
        if not (_COMMIT.fullmatch(commit) and _COMMIT.fullmatch(later)):
            return None
        # One commit a page and only the status: the compare lists files and commits too.
        done = self._run(["api", f"repos/{repo}/compare/{commit}...{later}?per_page=1", "--jq", ".status"])
        if done.returncode != 0:
            return None
        with self._lock:
            self.rest_calls += 1
        return {"identical": True, "ahead": True, "behind": False, "diverged": False}.get(done.stdout.strip())

    def build(self, repo: str, sha: str, workflow: str) -> str | None:
        """How the build of a merge went (#3477): the runs of the workflow named `workflow` that
        a push of the commit `sha` started. `BUILT` when one succeeded; else `BUILDING` while
        one has not finished; else `BUILD_FAILED` when one ended otherwise; `NO_BUILD` when
        none ran, or each was skipped. None when GitHub did not answer. A run GitHub has not
        created yet reads as none: the caller gives a merge time before it believes that."""
        if not _COMMIT.fullmatch(sha):
            return None
        done = self._run(["api", f"repos/{repo}/actions/runs?head_sha={sha}&event=push&per_page=100"])
        if done.returncode != 0:
            return None
        try:
            runs = json.loads(done.stdout)["workflow_runs"]
        except (ValueError, KeyError, TypeError):
            return None
        if not isinstance(runs, list):
            return None
        with self._lock:
            self.rest_calls += 1
        mine = [run for run in runs if isinstance(run, dict) and run.get("name") == workflow and run.get("head_sha") == sha]
        if any(run.get("conclusion") == "success" for run in mine):
            return BUILT
        if any(run.get("status") != "completed" for run in mine):
            return BUILDING
        if any(run.get("conclusion") != "skipped" for run in mine):
            return BUILD_FAILED
        return NO_BUILD

    def pr_files(self, repo: str, number: int) -> list[dict] | None:
        """A PR's files with their patches, the first hundred, as REST lists them: where a
        digest PR's new pins are (chain.py, #3978). None when GitHub did not answer."""
        return self._pr_files(repo, number)

    def fact_true(self, fact: str, repo: str, number: int, chunk: int | None = None) -> bool | None:
        """Whether a wait's GitHub fact is true now (homelab#4176), asked for now: for
        `issue-closed` the issue is closed, for `pr-merged` the PR is merged, for
        `chunk-closed` the issue of the parent's `chunk` is closed (`_chunk_closed`). One
        request, for a fact the repo's read does not settle (reconciler.wait_facts_to_read).
        None when GitHub did not say, and for any other fact."""
        if fact == "chunk-closed":
            return None if chunk is None else self._chunk_closed(repo, number, chunk)
        if fact == "issue-closed":
            args, states = ["issue", "view", str(number), "--repo", repo, "--json", "state"], {"CLOSED": True, "OPEN": False}
        elif fact == "pr-merged":
            args, states = ["pr", "view", str(number), "--repo", repo, "--json", "state"], {"MERGED": True, "OPEN": False, "CLOSED": False}
        else:
            return None
        done = self._run(args)
        if done.returncode != 0:
            return None
        with self._lock:
            self.rest_calls += 1
        try:
            state = json.loads(done.stdout).get("state")
        except (ValueError, AttributeError):
            return None
        return states.get(str(state).upper())

    def _chunk_closed(self, repo: str, parent: int, chunk: int) -> bool | None:
        """Whether a sub-issue of the parent that carries the chunk's line (`names_chunk`) is
        closed, as completed or as not planned (homelab#4675). False while the chunk is not
        filed or its issue is open. REST lists the sub-issues with their bodies, and a parent
        has at most a hundred: one request. None when GitHub did not answer."""
        done = self._run(["api", f"repos/{repo}/issues/{parent}/sub_issues?per_page=100"])
        if done.returncode != 0:
            return None
        try:
            subs = json.loads(done.stdout)
        except ValueError:
            return None
        with self._lock:
            self.rest_calls += 1
        if not isinstance(subs, list):
            return None
        return any(isinstance(sub, dict) and sub.get("state") == "closed" and names_chunk(sub.get("body"), chunk, parent) for sub in subs)

    def issue_comments(self, repo: str, number: int) -> list[Comment]:
        """An issue's comments as they are now, oldest first, whoever wrote them: the caller
        decides whom it trusts (closes_on.py, homelab#4506). Raises when GitHub does not answer."""
        found = _issue_comments(repo, number, self._run)
        with self._lock:
            self.rest_calls += 1
        return [
            Comment(_rest_login(one.get("user")), one.get("body") or "", one.get("created_at") or "", one.get("html_url") or "")
            for one in found
        ]

    def write_verdict(self, repo: str, sha: str, state: str, description: str, url: str | None = None) -> None:
        """Write the `pipeline/review` status on the commit, as whoever `gh` is: on pilot the
        App (`core`), the only identity that holds statuses: write. A status is on a commit,
        not on a PR: the caller decides whether that commit is still a PR's head."""
        args = ["api", "-X", "POST", f"repos/{repo}/statuses/{sha}", "-f", f"state={state}"]
        args += ["-f", f"context={VERDICT_CONTEXT}", "-f", f"description={description[:VERDICT_DESCRIPTION_MAX]}"]
        if url:
            args += ["-f", f"target_url={url}"]
        done = self._run(args)
        if done.returncode != 0:
            raise GitHubError(f"{repo} status on {sha[:12]}: {done.stderr.strip()[:200]}")
        with self._lock:
            self.rest_calls += 1

    def request_review(self, repo: str, number: int, login: str) -> None:
        """Ask `login` for a review of the PR, as whoever `gh` is (on pilot the App): GitHub
        notifies them and lists the PR under their review requests. Asking someone who is
        already asked changes nothing."""
        done = self._run(["api", "-X", "POST", f"repos/{repo}/pulls/{number}/requested_reviewers", "-f", f"reviewers[]={login}"])
        if done.returncode != 0:
            raise GitHubError(f"{repo}#{number} review request: {done.stderr.strip()[:200]}")
        with self._lock:
            self.rest_calls += 1

    def failed_runs(self, repo: str, sha: str) -> list[tuple[int, str]]:
        """The workflow runs on the commit that failed on their first attempt (a conclusion in
        `RERUN_CONCLUSIONS`), as (run ID, workflow name) in ID order, asked for now. A run that
        is still going, and one someone re-ran already (`run_attempt` over 1, the operator's
        included), are left out: a run is re-run once (#3416). The newest hundred are read."""
        done = self._run(["api", f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100"])
        if done.returncode != 0:
            raise GitHubError(f"{repo} runs of {sha[:12]}: {done.stderr.strip()[:200]}")
        with self._lock:
            self.rest_calls += 1
        try:
            runs = json.loads(done.stdout).get("workflow_runs") or []
        except (ValueError, AttributeError) as exc:
            raise GitHubError(f"{repo} runs of {sha[:12]}: not a list of runs") from exc
        found = []
        for run in runs:
            if not isinstance(run, dict) or type(run.get("id")) is not int:
                continue
            if (
                run.get("head_sha") == sha
                and run.get("status") == "completed"
                and run.get("conclusion") in RERUN_CONCLUSIONS
                and run.get("run_attempt", 1) == 1
            ):
                found.append((run["id"], str(run.get("name") or "")))
        return sorted(found)

    def pr_head(self, repo: str, number: int) -> str:
        """The commit a PR's head is at, asked for now: the re-run's last look before it runs a
        head again (homelab#4410). Raises when GitHub does not answer with a commit."""
        done = self._rest(["api", f"repos/{repo}/pulls/{number}"], f"{repo}#{number} head")
        try:
            sha = json.loads(done.stdout)["head"]["sha"]
        except (ValueError, KeyError, TypeError) as exc:
            raise GitHubError(f"{repo}#{number} head: no head commit in the answer") from exc
        if not isinstance(sha, str) or not _COMMIT.fullmatch(sha):
            raise GitHubError(f"{repo}#{number} head: no head commit in the answer")
        return sha

    def rerun_failed_jobs(self, repo: str, run_id: int) -> None:
        """Run the failed jobs of a workflow run again (`gh run rerun --failed`), as whoever `gh`
        is: on pilot the App, which needs actions: write for it (#3416). GitHub refuses a run
        that is still going."""
        done = self._run(["run", "rerun", str(run_id), "--failed", "--repo", repo])
        if done.returncode != 0:
            raise GitHubError(f"{repo} rerun of run {run_id}: {done.stderr.strip()[:200]}")
        with self._lock:
            self.rest_calls += 1

    def ask_rebase(self, repo: str, number: int, author: str) -> bool:
        """Ask Renovate to rebase its PR, as whoever `gh` is (on pilot the App, with pull
        requests write; #3539): the rebase box in the PR body ticked, in the body as GitHub
        has it now, so nothing Renovate wrote since the read is lost; a box already ticked is
        left as it is (Renovate has not acted on it yet). False when the body has no box to
        tick; raises with GitHub's message when a request fails, and with no request sent for
        any other author. Dependabot is one of those: it takes its rebase command only from
        someone with push access, and answers the App's with a refusal (homelab#4773)."""
        if author != RENOVATE:
            raise GitHubError(f"{repo}#{number} rebase: no way to ask {author or 'no author'}")
        done = self._rest(["api", f"repos/{repo}/pulls/{number}"], f"{repo}#{number} body")
        try:
            body = json.loads(done.stdout).get("body") or ""
        except (ValueError, AttributeError) as exc:
            raise GitHubError(f"{repo}#{number} body: not JSON") from exc
        if _REBASE_TICKED.search(body):
            return True
        ticked, count = _REBASE_BOX.subn(r"[x]\1", body, count=1)
        if not count:
            return False
        self._rest(["api", "-X", "PATCH", f"repos/{repo}/pulls/{number}", "-f", f"body={ticked}"], f"{repo}#{number} rebase box")
        return True

    def _rest(self, args: list[str], what: str) -> subprocess.CompletedProcess:
        """One REST request, counted; raises with GitHub's message, after `what`, when it fails."""
        done = self._run(args)
        if done.returncode != 0:
            raise GitHubError(f"{what}: {done.stderr.strip()[:200]}")
        with self._lock:
            self.rest_calls += 1
        return done

    def pull_request(
        self, repo: str, number: int, issue_repo: str, reviewed_heads: Collection[str] = ()
    ) -> PullRequest:
        """One PR as it is now, never from the cache: the merge script's read before a merge.
        The same facts as `read` gives, parsed the same way, the revert rule's included: a
        dependency PR's reverts are searched again (the cache's are kept if that fails). Only
        patch IDs come from the cache, a head's never changing; `reviewed_heads`, the heads
        its review items name, are asked for when the cache lacks them. A dependency PR's
        head has its ID from the diff its digest rule reads here."""
        owner, name = repo.split("/")
        args = ["api", "graphql", "-f", f"query={PR_QUERY}{PR_FRAGMENTS}", "-f", f"owner={owner}", "-f", f"name={name}"]
        done = self._run([*args, "-F", f"number={number}"])
        if done.returncode != 0:
            raise GitHubError(f"{repo}#{number} graphql: {done.stderr.strip()[:200]}")
        body = json.loads(done.stdout)
        node = ((body.get("data") or {}).get("repository") or {}).get("pullRequest")
        if body.get("errors") or node is None:
            raise GitHubError(f"{repo}#{number} graphql: {str(body.get('errors') or 'no such pull request')[:200]}")
        with self._lock:
            self.graphql_calls += 1
            self.graphql_cost += body["data"]["rateLimit"]["cost"]
        if node.get("state") != "OPEN":
            return _pr(repo, node, issue_repo)
        self._read_files(repo, [node])
        self._mark_digests(repo, [node], {})
        found = _pr(repo, node, issue_repo)
        # The patch IDs the reads kept, and this head's from its diff when they have none
        # (#3520): a carried pass is a review record to `merge_block`, as to the reconciler.
        with self._lock:
            data = (self._cache.get(repo) or {}).get("data") or {}
            cached, cached_reverts = dict(data.get("patchIds") or {}), data.get("reverts")
        kept, unread = self._patch_ids(repo, [node], cached, {number: reviewed_heads})
        found = _with_patch_ids(found, kept.get(str(number)) or {}, bool(unread))
        if found.author not in DEPENDENCY_AUTHORS:
            return found
        now = datetime.now(UTC)
        reverts = self._reverts(repo, [node], now, cached_reverts)
        return replace(found, reverted_by=reverted_by(node.get("versionLines"), reverts, now))

    def merged(
        self, repo: str, since: datetime, until: datetime, issue_repo: str, reviewed_heads: Mapping[int, Collection[str]]
    ) -> tuple[list[PullRequest], bool]:
        """The repo's PRs merged from `since` to before `until`, each at the head it merged
        with, and whether that is all of them: the invariant checker's read (invariants.py),
        asked now, never from the cache, and kept nowhere. Each is parsed as `pull_request`
        parses an open one, with what GitHub still answers after a merge: the approvals of
        the head, its files, its patch ID and those of `reviewed_heads` (the heads its review
        items name, by number), and for a dependency PR whether it is digest-only.

        A dependency PR whose digest rule got no answer (a failed request, or the head's push
        not among its branch's newest hundred changes) is `head_unsettled`: the rule could not
        be judged, which is not the same as "not digest-only". A patch ID that could not be
        read is `patch_ids_unread`, as on an open PR.

        Newest change first, 50 a page: a merge changes its PR, so a page that ends before
        `since` has every merge of the window before it. Not all of them when `MERGED_PAGES`
        pages did not reach back that far. Raises when GitHub refuses a page."""
        owner, name = repo.split("/")
        nodes: list[dict] = []
        cursor, complete = None, False
        for _ in range(MERGED_PAGES):
            args = ["api", "graphql", "-f", f"query={MERGED_QUERY}{PR_FRAGMENTS}", "-f", f"owner={owner}", "-f", f"name={name}"]
            if cursor:
                args += ["-f", f"cursor={cursor}"]
            done = self._run(args)
            if done.returncode != 0:
                raise GitHubError(f"{repo} graphql: {done.stderr.strip()[:200]}")
            body = json.loads(done.stdout)
            if body.get("errors"):
                raise GitHubError(f"{repo} graphql: {str(body['errors'])[:200]}")
            with self._lock:
                self.graphql_calls += 1
                self.graphql_cost += body["data"]["rateLimit"]["cost"]
            page = body["data"]["repository"]["pullRequests"]
            nodes += page["nodes"]
            if not page["pageInfo"]["hasNextPage"] or (page["nodes"] and _time(page["nodes"][-1]["updatedAt"]) < since):
                complete = True
                break
            cursor = page["pageInfo"]["endCursor"]
        nodes = [node for node in nodes if since <= _time(node["mergedAt"]) < until]
        self._read_files(repo, nodes)
        self._mark_digests(repo, nodes, {}, merged=True)
        for node in nodes:
            bot = _login(node.get("author")) in DEPENDENCY_AUTHORS and not node.get("isCrossRepository")
            if bot and not isinstance(node.get("digestOnly"), bool):
                node["headUnsettled"] = True
        kept, unread = self._patch_ids(repo, nodes, {}, reviewed_heads)
        return [
            _with_patch_ids(_pr(repo, node, issue_repo), kept.get(str(node["number"])) or {}, str(node["number"]) in unread)
            for node in nodes
        ], complete

    def _read_files(self, repo: str, nodes: list[dict], notes: list[str] | None = None) -> None:
        """Put every changed file on the node of each Docs index PR that has more than the
        hundred its query gave (homelab#4874), not a fork's: one GraphQL query a hundred files,
        at each read. Any other PR, and one of more than `FILE_PAGES` pages, keeps its cut list
        and costs nothing. A list that could not be read whole leaves the node's cut one,
        marks it `filesUnread` and is a note: the next full read asks again."""
        for node in nodes:
            files = node.get("files")
            if _login(node.get("author")) != DOCS_INDEX_AUTHOR or node.get("isCrossRepository") or not files:
                continue
            if not len(files["nodes"]) < files["totalCount"] <= 100 * FILE_PAGES:
                continue
            found = self._all_files(repo, node["number"], node["headRefOid"])
            if found is not None:
                node["files"] = {"totalCount": len(found), "nodes": found}
                continue
            node["filesUnread"] = True
            if notes is not None:
                notes.append(f"#{node['number']}: its files past the first {len(files['nodes'])} were not read")

    def _all_files(self, repo: str, number: int, head: str) -> list[dict] | None:
        """Every changed file of a PR at `head`, as GraphQL lists them (path and change type).
        None when GitHub did not answer, when the PR's head is another commit by now, and when
        the pages don't hold as many files as GitHub counts."""
        owner, name = repo.split("/")
        nodes: list[dict] = []
        cursor = None
        for _ in range(FILE_PAGES):
            args = ["api", "graphql", "-f", f"query={FILES_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}"]
            if cursor:
                args += ["-f", f"cursor={cursor}"]
            done = self._run(args)
            if done.returncode != 0:
                return None
            try:
                body = json.loads(done.stdout)
                cost, pull = body["data"]["rateLimit"]["cost"], body["data"]["repository"]["pullRequest"]
                files, page = pull["files"], pull["files"]["pageInfo"]
                found, total = files["nodes"], files["totalCount"]
            except (ValueError, KeyError, TypeError):
                return None
            with self._lock:
                self.graphql_calls += 1
                self.graphql_cost += cost
            if body.get("errors") or pull["headRefOid"] != head:
                return None
            nodes += found
            if not page["hasNextPage"]:
                # Each path once: a list that changed between two pages is not all of it.
                return nodes if len({entry["path"] for entry in nodes}) == total else None
            cursor = page["endCursor"]
        return None

    def _mark_digests(
        self,
        repo: str,
        nodes: list[dict],
        known: dict[str, bool],
        *,
        now: datetime | None = None,
        unsettled_since: dict[str, str] | None = None,
        notes: list[str] | None = None,
        merged: bool = False,
    ) -> None:
        """Set `digestOnly`, `versionLines` and `imagePins` on each open dependency PR's node: from `known`
        by its head, or from its diff, one REST request a PR. A PR whose files GraphQL already
        shows are not all modified, or not all read, is not digest-only without asking, and its
        diff is still read for its version lines (the revert rule). A failed request leaves
        the node without them (not digest-only, no revert seen), and the next full read asks
        again. `merged`: the nodes are merged PRs (`merged`), whose branch is gone."""
        asked = []
        for node in nodes:
            author = _login(node.get("author"))
            if author not in DEPENDENCY_AUTHORS or node.get("isCrossRepository"):
                continue
            head = node["headRefOid"]
            if head in known:
                (node["digestOnly"], node["versionLines"], node["imagePins"]), node["digestRule"] = known[head], DIGEST_RULE
                continue
            if node.get("baseRefName"):
                asked.append(node)
        # After a merge to trunk the bots rebase every open PR, and asking about each new head
        # in turn took most of the tick's time (#3352): a few are asked at once. Each request
        # changes only its own node; the notes are added in the PRs' order.
        with ThreadPoolExecutor(max_workers=DIGEST_WORKERS) as pool:
            found = list(pool.map(lambda node: self._mark_digest(repo, node, now, unsettled_since, merged), asked))
        if notes is not None:
            notes.extend(note for note in found if note)

    def _mark_digest(
        self, repo: str, node: dict, now: datetime | None, unsettled_since: dict[str, str] | None, merged: bool = False
    ) -> str | None:
        """`_mark_digests` for one PR whose head has no answer yet, by its diff and its push.
        Returns the read's note about the head, if it has one."""
        author, head = _login(node.get("author")), node["headRefOid"]
        files = node.get("files") or {"totalCount": 0, "nodes": []}
        ruled_out = files["totalCount"] > len(files["nodes"]) or any(f.get("changeType") != "MODIFIED" for f in files["nodes"])
        # The head the query read, by its SHA: a push since then can't lend this head
        # its diff. Three dots compare from the merge base, as the PR's own diff does.
        done = self._run(["api", f"repos/{repo}/compare/{node['baseRefName']}...{head}"])
        # Unread until the diff is: `_patch_ids` then leaves the head out and asks no second
        # time in this read, and the next full read compares the head again.
        node[_HEAD_PATCH] = (False, None)
        if done.returncode != 0:
            return None
        try:
            found = json.loads(done.stdout)
            files, commits, total = found.get("files"), found.get("commits"), found.get("total_commits")
        except (ValueError, AttributeError):
            return None
        with self._lock:
            self.rest_calls += 1
        if not isinstance(files, list):
            return None
        # The same diff gives the head's patch ID (#3520): no request of its own.
        node[_HEAD_PATCH] = (True, patch_id(files))
        node["versionLines"] = version_lines(files)
        node["imagePins"] = image_pins(files)
        if ruled_out or not (isinstance(commits, list) and bot_commits(commits, total, author) and digest_only(files)):
            node["digestOnly"], node["digestRule"] = False, DIGEST_RULE
            return None
        pushed = self._pushed_by(repo, node["headRefName"], head, merged=merged)
        if pushed is None:
            return None
        if pushed == OVERTAKEN:
            first = (unsettled_since or {}).get(head)
            since = datetime.fromisoformat(first) if first else now
            if now is not None and since is not None and now - since >= UNSETTLED_FOR:
                # The bound: read as before #3402, and cached as such.
                node["digestOnly"], node["digestRule"] = False, DIGEST_RULE
                return f"#{node['number']}: head {head[:12]} unsettled since {since:%H:%M} UTC, read as not digest-only"
            # No answer for this head: left out of the cache, and the next read is full.
            node["headUnsettled"] = True
            if since is not None:
                node["headUnsettledSince"] = since.isoformat()
            return f"#{node['number']}: head {head[:12]} unsettled, the branch's newest push is another commit"
        node["digestOnly"], node["digestRule"] = pushed == f"{author.removeprefix('app/')}[bot]", DIGEST_RULE
        return None

    def _patch_ids(
        self, repo: str, nodes: list[dict], cached: dict, reviewed_heads: Mapping[int, Collection[str]]
    ) -> tuple[dict[str, dict[str, str | None]], list[str]]:
        """The patch IDs of each open PR's head and of the heads its review items name, by
        its number (a string, as JSON keeps it) and SHA, each as `[ID, base]`: the ID and the
        base branch's name it was read against (#3541). `cached`'s, and from each head's diff
        against the PR's base now when it has none there, one REST request a head. A
        dependency PR's head that `_mark_digests` compared in this read has its ID from that
        diff (`_HEAD_PATCH`), asked no second time. Not a fork's. Any other head is dropped, a
        closed PR's all.

        A PR whose base branch is another than a cached head's (it was retargeted) has that
        head's ID dropped: the head keeps the old base and no ID, and is not read again
        against the new one, whose diff from it no review saw. So no pass carries from a head
        of the old base or onto one (`verdicts.carried`), and the next head is reviewed. A
        cached entry of another shape (an older cache) is asked for again.

        Also the PRs a head of which failed to read: the next full read asks again."""
        kept: dict[str, dict[str, list]] = {}
        asked: list[tuple[dict, str]] = []
        compared: list[tuple[tuple[dict, str], tuple[bool, str | None]]] = []
        for node in nodes:
            digest_diff = node.pop(_HEAD_PATCH, None)
            if node.get("isCrossRepository") or not node.get("baseRefName"):
                continue
            had = cached.get(str(node["number"])) or {}
            heads = kept[str(node["number"])] = {}
            for sha in [node["headRefOid"], *sorted(set(reviewed_heads.get(node["number"]) or ()) - {node["headRefOid"]})]:
                entry = had.get(sha)
                if _patch_entry(entry):
                    value, base = entry
                    heads[sha] = [value if base == node["baseRefName"] else None, base]
                elif sha == node["headRefOid"] and digest_diff is not None:
                    compared.append(((node, sha), digest_diff))
                else:
                    asked.append((node, sha))
        with ThreadPoolExecutor(max_workers=DIGEST_WORKERS) as pool:
            found = list(pool.map(lambda job: self._patch_id(repo, job[0]["baseRefName"], job[1]), asked))
        unread = set()
        for (node, sha), (read, value) in [*compared, *zip(asked, found, strict=True)]:
            if read:
                kept[str(node["number"])][sha] = [value, node["baseRefName"]]
            else:
                unread.add(str(node["number"]))
        return kept, sorted(unread)

    def read_patch_ids(self, pr: PullRequest, heads: Collection[str]) -> PullRequest:
        """The PR with the patch IDs of `heads` it lacks, each read against its base now, one
        REST request a head: for the heads whose reviews left the item lookback, which the
        repo's read keeps no ID of (`verdicts.tripwire`, homelab#4634). What is read is kept in
        the cache with the repo's read, so it is asked again only after the next full one. A
        head GitHub did not answer for is `patch_ids_unread`, as in `read`."""
        asked = sorted(set(heads) - set(dict(pr.patch_ids)))
        with ThreadPoolExecutor(max_workers=DIGEST_WORKERS) as pool:
            answers = list(pool.map(lambda sha: self._patch_id(pr.repo, pr.base_ref, sha), asked))
        found = {sha: value for sha, (read, value) in zip(asked, answers, strict=True) if read}
        if found:
            with self._lock:
                data = (self._cache.get(pr.repo) or {}).get("data")
                if data is not None:
                    kept = data.setdefault("patchIds", {}).setdefault(str(pr.number), {})
                    kept.update({sha: [value, pr.base_ref] for sha, value in found.items()})
                    self._save()
        return replace(
            pr,
            patch_ids=(*pr.patch_ids, *found.items()),
            patch_bases=(*pr.patch_bases, *((sha, pr.base_ref) for sha in found)),
            patch_ids_unread=pr.patch_ids_unread or len(found) < len(asked),
        )

    def _patch_id(self, repo: str, base: str, sha: str) -> tuple[bool, str | None]:
        """The patch ID of a head, by its SHA, and whether GitHub answered. Three dots compare
        from the merge base, as the PR's own diff does: an earlier head's diff from `base` is
        the one it had, whatever that branch did since. Only while the PR's base is `base`: a
        diff from another branch is another diff, so the cache keeps the name with the ID and
        drops a retargeted PR's (`_patch_ids`, #3541). The ID covers what `patch_id` says: the
        files, their status and names, and every hunk's lines and function context, not its
        line numbers."""
        done = self._run(["api", f"repos/{repo}/compare/{base}...{sha}"])
        if done.returncode != 0:
            return False, None
        try:
            files = json.loads(done.stdout).get("files")
        except (ValueError, AttributeError):
            return False, None
        with self._lock:
            self.rest_calls += 1
        if not isinstance(files, list):
            return False, None
        return True, patch_id(files)

    def _reverts(self, repo: str, nodes: list[dict], now: datetime, cached: list | None) -> list[dict]:
        """The PRs merged within `REVERT_WINDOW` whose body says `Reverts #<n>`, each with the
        version lines the PRs it reverts added (`version_lines`). Asked only while the repo
        has an open dependency PR: one search a full read, and one files request for each
        revert not seen before (a merged PR's diff doesn't change). A failed search keeps
        what the last read found; a revert whose diff could not be read is asked again."""
        known = {entry["number"]: entry for entry in cached or [] if isinstance(entry, dict) and "number" in entry}
        if not any(_login(node.get("author")) in DEPENDENCY_AUTHORS for node in nodes):
            return []
        since = (now - REVERT_WINDOW).date().isoformat()
        query = f"repo:{repo} is:pr is:merged merged:>={since} in:body reverts"
        done = self._run(["api", "-X", "GET", "search/issues", "-f", f"q={query}", "-f", "per_page=100"])
        if done.returncode != 0:
            return list(known.values())
        try:
            hits = json.loads(done.stdout)["items"]
        except (ValueError, KeyError, TypeError):
            return list(known.values())
        with self._lock:
            self.rest_calls += 1
        found = []
        for hit in hits if isinstance(hits, list) else []:
            number = hit.get("number")
            if number in known:
                found.append(known[number])
                continue
            targets = sorted({int(n) for named, n in _REVERTS.findall(hit.get("body") or "") if named in ("", repo)})
            lines: list[list[str]] = []
            for target in targets:
                files = self._pr_files(repo, target)
                if files is None:
                    break
                lines += version_lines(files)
            else:
                merged_at = (hit.get("pull_request") or {}).get("merged_at")
                found.append({"number": number, "reverted": targets, "merged_at": merged_at, "lines": lines})
        return found

    def _pr_files(self, repo: str, number: int) -> list[dict] | None:
        """A PR's files with their patches (the first hundred), or None when GitHub did not answer."""
        done = self._run(["api", f"repos/{repo}/pulls/{number}/files?per_page=100"])
        if done.returncode != 0:
            return None
        try:
            files = json.loads(done.stdout)
        except ValueError:
            return None
        with self._lock:
            self.rest_calls += 1
        return files if isinstance(files, list) else None

    def _branches(self, repo: str, open_issues: list[dict], open_prs: list[dict], notes: list[str]) -> list[dict] | None:
        """The repo's branches as the cache keeps them (`_branch`): each one's name, tip and the
        issue it is named for, and, for a branch that could claim an open issue, the heads of
        the closed PRs from it. The list is asked for a hundred a request, at most
        `BRANCH_PAGES`; then the closed PRs of each such branch, one request a branch, a few
        side by side. No other branch costs a request. A failed request is a note in `notes`:
        None when it was the list's, and a branch without its closed heads otherwise."""
        listed: list[dict] = []
        for page in range(1, BRANCH_PAGES + 1):
            done = self._run(["api", f"repos/{repo}/branches?per_page=100&page={page}"])
            if done.returncode != 0:
                notes.append(f"the branches were not read: {done.stderr.strip()[:200]}")
                return None
            try:
                found = json.loads(done.stdout)
            except ValueError:
                found = None
            if not isinstance(found, list) or not all(
                isinstance(entry, dict)
                and isinstance(entry.get("name"), str)
                and isinstance((entry.get("commit") or {}).get("sha"), str)
                for entry in found
            ):
                notes.append("the branches were not read: GitHub's answer is not a list of branches")
                return None
            with self._lock:
                self.rest_calls += 1
            listed += found
            if len(found) < 100:
                break
        else:
            notes.append(f"{100 * BRANCH_PAGES} branches or more: any past them are left out")
        is_open = {node["number"] for node in open_issues}
        # Every open PR's head by name, a fork's included, as the script's `fetch_repo` has them.
        heads = {node["headRefName"] for node in open_prs}
        branches = []
        for entry in listed:
            named = NAMED_BRANCH.match(entry["name"])
            branches.append(
                {
                    "name": entry["name"],
                    "sha": entry["commit"]["sha"],
                    "issue": int(named.group(1)) if named else None,
                    "closedHeads": None,
                }
            )
        asked = [branch for branch in branches if branch["issue"] in is_open and branch["name"] not in heads]
        with ThreadPoolExecutor(max_workers=DIGEST_WORKERS) as pool:
            found_heads = list(pool.map(lambda branch: self._closed_heads(repo, branch["name"]), asked))
        for branch, closed in zip(asked, found_heads, strict=True):
            if closed is None:
                notes.append(f"branch {branch['name']}: its closed PRs were not read")
            else:
                branch["closedHeads"] = closed
        return branches

    def settle_branches(self, repo: str, read: Read, issues: Collection[int]) -> Read:
        """The read of a repo whose issues are not read, with the closed heads of each branch
        there that could claim one of `issues`, the open issues of the issue repo (homelab#4338):
        named for one, and no open PR of `repo` has a head of its name. One request a branch, a
        few side by side, and the answers are kept in the cache with the repo's read, so a pass
        asks only about a branch, or an issue, that is new since the repo's last full read. A
        failed request is a note on the read returned, not kept: the next pass asks again."""
        heads = {pr.head_ref for pr in read.prs if pr.state == "open"}
        asked = [
            branch.name
            for branch in read.branches or ()
            if branch.issue in issues and branch.name not in heads and branch.closed_heads is None
        ]
        if not asked:
            return read
        with ThreadPoolExecutor(max_workers=DIGEST_WORKERS) as pool:
            answers = list(pool.map(lambda name: self._closed_heads(repo, name), asked))
        found = {name: closed for name, closed in zip(asked, answers, strict=True) if closed is not None}
        if found:
            with self._lock:
                data = (self._cache.get(repo) or {}).get("data") or {}
                for entry in data.get("branches") or []:
                    if entry["name"] in found:
                        entry["closedHeads"] = found[entry["name"]]
                self._save()
        return replace(
            read,
            notes=[*read.notes, *(f"branch {name}: its closed PRs were not read" for name in asked if name not in found)],
            branches=tuple(
                replace(branch, closed_heads=tuple(found[branch.name])) if branch.name in found else branch
                for branch in read.branches or ()
            ),
        )

    def _closed_heads(self, repo: str, branch: str) -> list[str] | None:
        """The head SHAs of the PRs from this repo's `branch` that GitHub lists as closed, merged
        ones included, sorted; the newest hundred. None when GitHub did not answer."""
        owner = repo.split("/")[0]
        ref = urllib.parse.quote(f"{owner}:{branch}", safe="")
        done = self._run(["api", f"repos/{repo}/pulls?state=closed&head={ref}&per_page=100"])
        if done.returncode != 0:
            return None
        try:
            found = json.loads(done.stdout)
        except ValueError:
            return None
        if not isinstance(found, list):
            return None
        with self._lock:
            self.rest_calls += 1
        shas = set()
        for pr in found:
            head = pr.get("head") if isinstance(pr, dict) else None
            sha = head.get("sha") if isinstance(head, dict) else None
            if isinstance(sha, str):
                shas.add(sha)
        return sorted(shas)

    def _pushed_by(self, repo: str, branch: str, head: str, *, merged: bool = False) -> str | None:
        """Who pushed the branch's newest change, when that change set it to `head`: GitHub's
        own record of the push (the activity API), which a commit's author and committer,
        written by whoever made the commit, are not. `OVERTAKEN` when the newest push set
        another commit (one since the query, or the head's own not recorded yet: #3402), ""
        when the newest change is no push or none is recorded, None when GitHub did not
        answer.

        `merged`: the PR merged, so its branch is deleted, or in use again by the bot's next
        PR. The change that set it to `head` is then looked for among the branch's newest
        hundred, and it is `OVERTAKEN` when none of them did."""
        ref = urllib.parse.quote(f"refs/heads/{branch}", safe="")
        done = self._run(["api", f"repos/{repo}/activity?ref={ref}&per_page={100 if merged else 1}"])
        if done.returncode != 0:
            return None
        try:
            newest = json.loads(done.stdout)
        except ValueError:
            return None
        with self._lock:
            self.rest_calls += 1
        if merged and isinstance(newest, list):
            newest = [entry for entry in newest if isinstance(entry, dict) and entry.get("after") == head][:1]
            if not newest:
                return OVERTAKEN
        if not isinstance(newest, list) or not newest or not isinstance(newest[0], dict):
            return ""
        entry = newest[0]
        if entry.get("activity_type") not in ("push", "force_push", "branch_creation"):
            return ""
        if entry.get("after") != head:
            return OVERTAKEN
        return str((entry.get("actor") or {}).get("login") or "")

    def merge(self, repo: str, number: int, sha: str) -> None:
        """Squash-merge the PR as whoever `gh` is (on pilot the App, `core`), only while its
        head is `sha`: GitHub refuses the merge when the head has moved. Raises with GitHub's
        message when the merge is refused; the caller reads the PR again to see what is true."""
        done = self._run(["pr", "merge", str(number), "--repo", repo, "--squash", "--match-head-commit", sha])
        if done.returncode != 0:
            raise GitHubError(f"{repo}#{number} merge at {sha[:12]}: {done.stderr.strip()[:200]}")
        with self._lock:
            self.rest_calls += 1

    def forget(self, repo: str) -> None:
        """Drop the repo's cached read, so the next `read` is a full one: for a change this
        process made that no probe sees (a commit status)."""
        with self._lock:
            if self._cache.pop(repo, None) is not None:
                self._save()

    def _probe(self, path: str, etag: str | None) -> tuple[bool, str | None]:
        args = ["api", "-i", path]
        if etag:
            args += ["-H", f"If-None-Match: {etag}"]
        done = self._run(args)
        head = done.stdout.split("\r\n\r\n", 1)[0].split("\n\n", 1)[0].splitlines()
        status = head[0].split()[1] if head and head[0].startswith("HTTP/") else ""
        if status == "304":
            with self._lock:
                self.rest_unchanged += 1
            return False, etag
        if done.returncode != 0 or status != "200":
            raise GitHubError(f"{path}: {(done.stderr.strip() or status or 'no answer')[:200]}")
        with self._lock:
            self.rest_calls += 1
        new = next((ln.split(":", 1)[1].strip() for ln in head[1:] if ln.lower().startswith("etag:")), None)
        return True, new

    def _full(self, repo: Repo, since: datetime) -> dict:
        owner, name = repo.name.split("/")
        data: dict = {"open": [], "closed": [], "docs": [], "notes": [], "open_prs": [], "done_prs": [], "codeowners": ""}
        cursor = None
        while True:
            args = ["api", "graphql", "-f", f"query={QUERY}{PR_FRAGMENTS}", "-f", f"owner={owner}", "-f", f"name={name}"]
            args += ["-f", f"since={since.strftime('%Y-%m-%dT%H:%M:%SZ')}"]
            args += ["-f", f"tree=HEAD:{repo.work_docs or '.no-work-docs'}"]
            # -F: a typed value. The PRs and CODEOWNERS are asked for on the first page only.
            args += ["-F", f"issues={'true' if repo.issues else 'false'}"]
            args += ["-F", f"prs={'true' if cursor is None else 'false'}"]
            if cursor:
                args += ["-f", f"cursor={cursor}"]
            done = self._run(args)
            if done.returncode != 0:
                raise GitHubError(f"{repo.name} graphql: {done.stderr.strip()[:200]}")
            body = json.loads(done.stdout)
            if body.get("errors"):
                raise GitHubError(f"{repo.name} graphql: {str(body['errors'])[:200]}")
            with self._lock:
                self.graphql_calls += 1
                self.graphql_cost += body["data"]["rateLimit"]["cost"]
            found = body["data"]["repository"]
            if cursor is None:
                data["open_prs"] = found["openPrs"]["nodes"]
                data["done_prs"] = found["donePrs"]["nodes"]
                data["codeowners"] = (found.get("codeowners") or {}).get("text") or ""
                if found["openPrs"]["pageInfo"]["hasNextPage"]:
                    data["notes"].append("over 100 open PRs: the newest are left out")
                last = data["done_prs"][-1] if len(data["done_prs"]) == 50 else {}
                edge = last.get("mergedAt") or last.get("closedAt")
                if edge and _time(edge) >= since:
                    data["notes"].append("over 50 PRs merged or closed in the window: the oldest are left out")
            if not repo.issues:
                return data
            data["open"] += found["open"]["nodes"]
            if cursor is None:
                data["closed"] = found["closed"]["nodes"]
                data["docs"] = (found["workDocs"] or {}).get("entries", [])
                if found["closed"]["pageInfo"]["hasNextPage"]:
                    data["notes"].append(CLOSED_CUT)
            if not found["open"]["pageInfo"]["hasNextPage"]:
                return data
            cursor = found["open"]["pageInfo"]["endCursor"]

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._cache))
        tmp.replace(self._path)
