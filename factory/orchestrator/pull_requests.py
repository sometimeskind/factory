"""The reconciler's PR side: which items follow from the facts on a PR.

`decide` is pure, like the issue side: PRs, the board's pipeline items (open ones and those
closed within the item lookback) and each repo's CODEOWNERS in, actions out. A close comes
before the write that replaces it.

The rules (docs/how-it-works.md, "Rules that hold across the stages"; docs/README.md):

- A PR from a fork, or by anyone else who is not a trusted author or a dependency bot, gets
  nothing while open: no item and no run, a decision included (homelab#3940).
- **A dependency bot's PR** (#3001, "Dependency and bot PRs"; nothing while its author is in
  `ignored_authors`), in two lanes (#4038). **Review: no lane**: every bump that may start
  (`_may_start`, `_starts`) gets its `review` item, whatever any other bump of its repo is
  doing and in a held repo too, and waits in the board's queue with every other review; its
  `pr-approve` item or block `decision` is written as soon as its review closed. **Merge: one
  at a time a repo** (`_merge_lanes`, `_one_merge_a_repo`): a `merge` item is written for the
  oldest bump `merge_block` lets merge, and only while no bump of the repo is in flight
  (`_in_flight`: an open `merge` or `pr-merge` item on its head, or merged with no closed
  deploy check) and the repo is not held, so a deploy check blames the right bump. A merged
  bump whose deploy check has waited `OPERATOR_WAIT` (6 hours) on an open `decision`,
  `terraform-apply` or bootstrap item no longer holds the next merge (#3413), and the deploy check of
  whichever merges second names the other while the other's check is still open
  (`alongside`). Under an incident's pause (homelab#4654) a digest PR that carries the fix is
  not held by a bump the pause stops (`_stopped`), and goes before the repo's other bumps. A
  bump under the repo's
  `session_paths`, or over 100 files, gets a `session` item once (`/dependency-upgrades <n>`)
  and nothing else. Merged while that item is open (a merge by hand, or a session's before
  its Done), it is not in flight, from the first pass (#3738): nothing of it is live until
  the item's Done, which its deploy check waits on. One that conflicts gets nothing: the bot
  rebases it. A bump that may
  start gets a `review` item, or, digest-only or approved by the operator on its head with
  no review closed there (#3737; only in a repo with `merge = true`), no review, and its
  `merge` item in the merge lane: the approval is the verdict, so no review asks again. Its head goes
  to the operator (`pr-approve`, `_bot_approval`) once the review closed on it, when it is a
  major, held by `manual-review` or on a code-owned path, with the review's summary;
  a digest-only one on a code-owned path at its start. **A blocked head** (#3458) gets a
  `decision` instead (`block-decision`, keyed `dependency-block:<repo>:<pr>:<head>`), the
  block's reason first, with three options. Fix first and Close hold for the PR, on
  whichever head they were answered (homelab#4181: the bot moves the head on each trunk
  merge): Fix first writes one `assess` item on the PR (`_fix_first`, its note naming the
  head the review blocked and the block, `_fix_first_due`) and no work item, and from the
  answer on the PR is `_fixing`, so a head the bot moves to gets no review and no block
  decision; after Close (the operator's own) nothing more is written for the PR unless the
  operator approves its head. Merge anyway holds per head, since it ends in an approval of
  one commit: it writes that head's pr-approve item, and a new head is reviewed again. It
  holds no other bump (#4038). It is superseded when the head moves, on the operator's
  approval of its head, and when the PR merges or closes ("Taken back", below).
  A head the bot rebased without
  changing the diff takes the pass of the review before (`verdicts.carried`, #3520): it
  gets no new review and goes on as if the review had closed on it. The
  operator's approval overrides a
  review's block. No continuation item: no stage owns the bot's branch. A head red for
  `RED_CI` (24 hours, from the earliest failure on it now) gets one `assess` item on the PR,
  its note naming the head; a new head starts the clock again. While that item is open the PR
  is `_fixing` too; an item a wait left (`DATED`) holds nothing of it (homelab#4889).
  **The rebase** (#3539): such
  a head of Renovate's, without a conflict (`CONFLICTING` or `UNKNOWN`), whose base moved
  since its failing checks began (`PullRequest.base_moved`: a fix that landed since is in
  none of them, and a bot rebases only on a conflict), gets a `bot-rebase` action once a base
  SHA: `ask_rebases` ticks Renovate's rebase box, and keeps the base it asked at by PR in
  `REBASES_FILE` (`asked_rebases`, passed back as `rebased`). No item and no run; the assess
  item and its clock are as before, and the rebase's new head starts the clock again.
  Dependabot is not asked (homelab#4773): it takes the command only from someone with push
  access, which the App has not, so its PR's red-CI note says that the factory cannot ask
  (`_red_ci_note`). **The hold**: no bump merges
  in a repo while the issue assess filed for an unhealthy bump there is open, unless it
  carries `hold-lifted` (`dependencies.holds`), nor while a merged bump's assess item is open;
  its bumps are still reviewed (#4038).
  **The revert rule**: a PR that puts back a version a revert merged in the last 30 days took
  out (`PullRequest.reverted_by`, read in github.py from the revert's `Reverts #<n>` and the
  reverted PR's diff) gets a `decision` (`reverted-version:<repo>:<pr>:<revert>`, homelab#4095)
  and no review or merge until the operator approves it. The decision is superseded on that
  approval, the merge or the close.
- **review**: a ready PR with green checks on its head that the operator has not approved,
  once per head commit. A head that conflicts with its base gets none: it can't merge, and
  its rebase makes a new head with a review of its own (the operator, 2026-11-28). A
  conflict GitHub has not computed yet counts as none, and a review item already open
  when the conflict shows stays. A review item nobody holds is superseded when the head
  moves, the checks fail, the PR goes back to draft, is approved, merged or closed, or a
  review of the same change passes (`carried`, #3520). A head whose change a review passed
  on another head gets none (`verdicts.carried`). **An answered escalate decision** (#3746):
  a head whose review closed last as a block of class `escalate` gets a review item again,
  cause `decision-answered`, once the operator answered the decision that review wrote
  (closed with resolution `answered`), and nothing while it is open or after it closed
  any other way. The board lists a run's decision only while it is open, so the pass reads
  it with `get_item` (`decisions_to_read`, `read_decisions`) once it leaves the operator's
  open items. No answer is a verdict: whatever was picked, the new review decides. Its run
  gets the decision in `item.json` (`answered_decision`, read again at the start).
- **work** (a continuation item): only on the factory's own branch `fix/loop-<N>`, by the
  App, when the ready PR conflicts, a check on its head failed, or the review the board
  closed last on its head is a `fixable` block (cause `review-block`); once per head commit
  and cause. After `continuation_limit` of them on one PR, or `fixable_rounds` of the
  `review-block` ones, the next is a `decision` item for the operator instead
  (`continuation-limit:<repo>:<pr>`, `fixable-limit:<repo>:<pr>`, homelab#4095): take the PR
  over or close it. It is superseded when the PR merges or closes. A conflict GitHub has not computed
  yet (`UNKNOWN`) writes none, and an open `conflict` one stays: only a `MERGEABLE` read
  of its head, or a new head, ends it (#3497). A failed check gets none in the pass that
  re-runs its head (`rerunning`, below): only a run that fails again is the work's.
- **rerun** (#3416, the operator's answer of 2026-12-02): a ready PR by a trusted author or a
  dependency bot, not from a fork, without a conflict, whose head has a failed check, gets
  its failed workflow runs run again (`gh run rerun --failed`), once a head (`reruns`; the
  heads asked are kept in `RERUNS_FILE`), and a run someone re-ran already is not run again
  (`GitHub.failed_runs`), nor any on a head the PR has left by the time of the re-run, which
  would cancel the new head's CI (homelab#4410). Not an item: the tick carries it out
  (`rerun`) and logs each run re-run (`event=rerun`) and their count (`reruns=` on the tick
  line), so a flaky job can be found and fixed (#3098). A draft gets none: a work run's draft fails on purpose.
- **pr-approve**: a ready PR with green checks whose diff touches a code-owned path (or any
  PR, with `[merge] approve_every_pr`, or in a repo whose entry sets it) and which the operator has not approved on its head,
  once the head has a passing verdict (`_passed`, homelab#4168): the review the board closed
  last on it passed (or a rebase carried a pass to it, `verdicts.carried`), or, where no review
  closed there, a mechanical success covers it (`verdicts.mechanical`). No item while the
  review is queued or running, nor after it blocked, nor while the head conflicts with its
  base (homelab#4774: resolving the conflict moves the head, so the approval would be
  wasted) or GitHub has not computed whether it does (`UNKNOWN`). The reconciler holds the
  item: it closes it as done on the approval or the merge, and as superseded when the head
  moves, the PR goes back to draft or is closed, a review blocks the head it is on
  (`review-block`; a dependency bot's, written on a block after Merge anyway, stays), or
  that head conflicts (`conflict`, a dependency bot's too; an `UNKNOWN` read leaves it,
  #3497). An item someone else wrote (a session's, held by the
  operator) is left alone here, and stands in the new one's place: closes_on.py closes it on
  the approval or the merge (homelab#4104). One the operator rejected is
  not written again for the same head. With each one written, the operator is asked for a
  review on GitHub (`request_reviews`): CODEOWNERS asks only for a code-owned path, and only
  when the PR is opened or leaves draft.
- **merge**: a PR the factory may merge at its head (`merge_block` says why not), once per
  head: ready, by a trusted author or a dependency bot and not from a fork, green, without a
  conflict, with `pipeline/review` `success` on the head and a review the board closed as
  `pass` there (a digest-only dependency PR, `verdicts.dependency_digests`, needs none where
  no review closed on the head, and on any PR the operator's approval of the head stands in
  for it and overrides a review's block there, #3737, homelab#4152), in a repo with
  `merge = true`, with the operator's approval
  of the head when the diff touches a code-owned path, `[merge] approve_every_pr` is set or the repo's entry sets it,
  or when a bot's bump that is not digest-only is a major or held by `manual-review`
  (`dependencies.operator_approves`), and with nothing of the operator's open on the PR; a
  bot's PR only in its repo's merge lane (above). A bot's PR under the repo's `session_paths` is never merged here: the operator's interactive
  session does it (`dependency-session`). Nobody claims a
  `merge` item: the merge script (merge.py) takes the open ones in the tick. It is superseded
  when any of that stops holding, closed as done when GitHub shows the merge, and
  superseded when the PR is closed. A conflict GitHub has not computed yet (`UNKNOWN`,
  `conflict-unknown`, the last condition asked) writes no merge item and supersedes none:
  the next decided read does (#3497).
- **pr-merge**: written by the merge script, not here, when GitHub refuses a merge. The
  reconciler holds it like a pr-approve item: done on the merge, superseded when the head
  moves, the PR goes back to draft or is closed. Any pr-merge item on a head, open or
  closed, settles that head: no `merge` item is written for it again.
- **deploy-check**: one per merged PR, with the issues the PR references. Written closed
  when the merge deploys nothing here (a satellite whose merge builds no chained image, as
  agent-matrix's: "deploys through homelab"; no changed
  path under the repo's `deploy_paths` and none pilot installs: "nothing to deploy"); otherwise claimable from
  `deploy_check_delay` after the merge. The ones written closed come after every open one
  of the pass: a closed one wakes assess for an issue no open deploy-check names yet. A
  merge under one of the repo's `hand_applied` prefixes first gets one `terraform-apply`
  item per module for the operator, and its deploy-check waits on them (`after`, #3312).
  One under a `cluster_applied` prefix (talos/ and what it reads: helm/, three directories
  under kubernetes/) gets the same item and wait, but the check does not name the module:
  the run still looks for the change (#3857).
  A Markdown file under a prefix does not count (#3389). A merge that changes a file pilot
  runs from an installed copy (`installed_paths`, less `not_installed`) gets one `manual`
  item for the operator to run the bootstrap again, and its deploy-check waits on it
  (`_bootstrap_items`, homelab#4818). The run of a check that waited on a `hand_applied`
  module's item, the bootstrap's or `silhouette`'s gets the time of each Done in `item.json`
  (`operator_dones`, homelab#4833, homelab#4837). A merged bump whose `session` item
  is open waits on that item too, by its ID (`after`, #3738). A dependency PR's deploy check
  names the repo's bumps merged before it whose own check is still open (`alongside`,
  #3413): the runner hands them to the run, which attributes a fault to any of them.
- **An unverified image** (homelab#3152, attestations.py): a digest-only bump that pins an
  image of ours whose attestation has not verified gets no pr-approve and no merge
  (`unverified-image`), and after `attestations.WAIT` one `decision` a head, which goes when
  the digest verifies, the operator approves the head, the head moves, or the PR merges or
  closes.
- **The satellite chain** (#3477, #3978): a merge that builds an image of `[chain]`
  (`chain.images`: a satellite's every merge, and a homelab PR under a chained
  image's `path`, as a whole; never one outside the chain)
  goes live only through Renovate's digest PR in the issue repo that pins the image, so no
  deploy-check is written at its merge and nothing wakes assess on its issues before the
  image is live. The tick reads the link (`chain.read`): the digest PRs whose pinned
  revision is the merge or a later commit, and while none carries it, the merge's build.
  Once the first merged digest PR's deploy-check closes with an outcome, the merge's is
  written closed with that outcome and `carried_by` naming that check (factory-board#55),
  and the board's trigger wakes assess on its issues, urgently when unhealthy. No build
  `BUILD_GRACE` after the merge: `nothing-to-deploy` in a satellite, the check as before in
  homelab. A failed build, or a build no digest PR carried within `digest_wait`: a `decision`
  for the operator (`chain-decision`), once, and the check still waits (`_chained`). The
  decision is superseded (`carried`) once a digest PR, open or merged, carries the merge, or
  once the merge's check is written (homelab#4140): its close wakes assess as any. Such a
  bump in the issue repo holds no merge while it waits (`_in_flight`): the digest PR is a bump
  there too. A digest PR's `review` and `deploy-check` items name the merges it carries
  (`carries`, homelab#4654), as the pass that first writes the item reads them: the board
  lets those items through an incident's pause when one is the fix's, and never adds a name to
  an item it has.
- A trusted author's PR closed unmerged is a `decision` item (`closed-unmerged:<repo>:<pr>`,
  homelab#4095): re-open it to the factory or leave it closed. It is superseded when the PR
  is reopened or merged.
- **The operator's decisions of homelab#4095** (the two limits, a close unmerged, a reverted
  version) are written once a key, with the first issue the PR references as their ticket,
  so their close wakes assess; the reconciler reads no answer. A key that aged out of the
  item lookback while its fact holds is written again.
- **Taken back** (homelab#4432): the board gives each decision the reconciler writes to the
  operator. Once the fact it asked about goes away, the pass supersedes it (never done: the
  reconciler answers nothing for the operator) while it is open and a person holds it
  (`reconciler.takes_back`); one a run holds, one someone else wrote and one the operator
  answered stay as they are. By the first part of its key, on these causes, which are the
  pairs the board accepts (`SUPERSEDE_CAUSES` in factory-board's kinds.py):
  `dependency-block` on `head-moved`, `approved`, `merged`, `closed`; `continuation-limit`
  and `fixable-limit` on `merged`, `closed`; `closed-unmerged` on `reopened`, `merged`;
  `reverted-version` on `approved`, `merged`, `closed`; `unverified-image` on `head-moved`,
  `approved`, `verified`, `merged`, `closed`; `chain-build` and `chain-digest` on `carried`;
  `orphaned-pr-limit` on `head-moved`, `merged`, `closed`.
- **Urgent** (#3460): a PR's `review`, `merge` and `deploy-check` items are written urgent
  when the PR references an issue that an open urgent item on the board is about (its
  `issue`, `ticket` or `issues`), or when it came from an urgent `work` item: one whose run
  closed naming the PR, an open one on the issue the PR's `fix/loop-<N>` branch is for, or a
  continuation item on the PR. Every other item is ordinary. The board's items are the
  pipeline's (`list_pipeline_items`) and the operator's open ones (`list_items`, read every
  pass), so an urgent decision or a bumped item of the operator's on the issue counts too.
  An item that is already open keeps its own urgency.
- An item a run holds is never closed here.

The verdict of a closed `review` item, and the mechanical ones, are written by verdicts.py.
Not built yet: a `pr-merge` item for a PR in a repo the factory may not merge.
"""

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from . import attestations, chain, codeowners, dependencies, verdicts
from .config import ChainImage, Config, Repo
from .github import (
    BUILD_FAILED,
    BUILT,
    DEPENDABOT,
    DEPENDENCY_AUTHORS,
    NO_BUILD,
    RENOVATE,
    Issue,
    PullRequest,
)
from .reconciler import (
    FACTORY_BRANCH,
    ORPHANED,
    RECONCILER,
    Action,
    _aware,
    _tickets,
    takes_back,
)

PR_ITEM_KINDS = ("pr-approve", "pr-merge")
# The items that, open on a dependency PR's head, put it in flight (`_in_flight`): its merge
# is under way (#4038). A review or an operator's item before the merge holds no other bump.
IN_FLIGHT_KINDS = ("merge", "pr-merge")
# The items of a digest PR that name the merges it carries (`carries`, homelab#4654), and the
# most names the board takes on one.
CARRIES_KINDS = ("review", "deploy-check")
MAX_CARRIES = 50
# How much of a review's summary a dependency PR's pr-approve item carries (the review
# role's "A dependency pull request" tells the run so; the item's summary is 500 at most).
REVIEW_SUMMARY_SHOWN = 300
# A closed item with one of these resolutions settles its head commit: it is not written again.
SETTLED = ("done", "rejected")
# A dependency PR whose head stays red this long gets an assess item on the PR (#3001,
# "Dependency and bot PRs"): the clock is per head, so a rebase starts it again.
RED_CI = timedelta(hours=24)
# The board's reason on the assess item an assess run's `wait` leaves (homelab#4889). As
# issue_state.py's, which the tick alone imports.
DATED = "dated"
# The action that asks Renovate to rebase its red PR onto a moved base (#3539), and the state
# file beside the tick's others that keeps the base SHA each PR was asked at.
BOT_REBASE = "bot-rebase"
REBASES_FILE = "bot-rebases.json"
# A repo's hold after an unhealthy bump: once its issue has been open this long, the operator
# gets an urgent item about it (#3001, "Dependency and bot PRs").
HOLD_NUDGE = timedelta(days=7)
# A merged bump whose open deploy check has waited this long on an operator item stops
# holding its repo's next merge (#3413, the operator's answer of 2026-12-02).
OPERATOR_WAIT = timedelta(hours=6)
# The operator items a deploy check waits on: the board's decision after two failed runs,
# and a hand-applied module's apply (`after`, #3312). The bootstrap's item is one too, by its
# key (`BOOTSTRAP_KEY`).
WAIT_KINDS = ("decision", "terraform-apply")
# The operator's `manual` item to run pilot's bootstrap again after a merge that changes what
# pilot runs from an installed copy (`_bootstrap_items`, homelab#4818): it names its PR by its
# key alone, which tells it from every other `manual` item.
MANUAL = "manual"
BOOTSTRAP_KEY = re.compile(r"bootstrap:([^:/#]+):(\d+)")
# What a deploy check's run is told that item's Done made live (`operator_dones`, homelab#4833).
PILOT = "pilot"
# The module of this repo's own Terraform, `infra/silhouette/` (`cluster_applied` in factory.toml),
# whose Done the run is told too (homelab#4837). Only a merge here has an apply item for it.
SILHOUETTE = "silhouette"
# The working rooms' part of what the bootstrap installs: their images are built on pilot, by a
# step of their own. Their code is this repo's `rooms/` (homelab#4864), and was homelab's `ucore/rooms/`.
ROOMS = ("rooms/", "ucore/rooms/")
# What the `talos` apply item's summary adds (homelab#4636): Talos creates missing inline-manifest
# objects at an apply and updates none, so a changed one is live only after homelab's skill.
TALOS_SYNC = (
    "If the change alters an inline manifest, run /sync-manifests after the apply and before marking this Done: "
    "the apply alone leaves existing objects as they are."
)
# The same for the `silhouette` item (homelab#4762): its own sync, since homelab's skill names a
# home node.
SILHOUETTE_SYNC = (
    "If the change alters an inline manifest, run `talosctl upgrade-k8s` against silhouette after the apply and before "
    "marking this Done (the command is in infra/silhouette/README.md, \"Syncing the inline manifests\"): "
    "the apply alone leaves existing objects as they are."
)
# The manifest sync an apply item's summary names, by module; no other module's names one.
MANIFEST_SYNCS = {"talos": TALOS_SYNC, SILHOUETTE: SILHOUETTE_SYNC}
# The operator's `session` item for a bump an interactive session merges (`_session_item`): it
# names its PR by its key alone. Open on a merged bump, the change is not rolled out yet
# (#3738): the bump holds no turn, and its deploy check waits on the item.
SESSION = "session"
SESSION_KEY = re.compile(r"dependency-session:([^:/#]+):(\d+)")
PR_SUBJECT = re.compile(r"pr (\S+)#(\d+)")
# `merge_block`'s answer while GitHub has not computed whether the head conflicts (`UNKNOWN`):
# no merge item is written, and an open one stays until a decided read (#3497).
CONFLICT_UNKNOWN = "conflict-unknown"
# The heads whose failed runs a pass asked to run again (#3416), in the state directory beside
# the tick's other files: once a head.
RERUNS_FILE = "reruns.json"
# The cause of a review item written again on a head once the operator answered the decision
# its review's `escalate` block wrote (#3746), and the resolution the board closes an answered
# item with.
DECISION_ANSWERED = "decision-answered"
ANSWERED = "answered"
# A review block on a dependency PR (#3458): the reconciler's `decision` item on the blocked
# head, under its key `dependency-block:<repo>:<pr>:<12 of the head>` (the board's keys take no
# `#` or `/`), and its three options. The board closes it with the option's 1-based index in
# `result.option` and its text in `result.answer` (#4071); it is read by the label before the
# text's first colon, or by the option the index names when there is no text.
BLOCK_KEY = re.compile(r"dependency-block:([^:/#]+):(\d+):([0-9a-f]{12})")
FIX_FIRST = "Fix first"
MERGE_ANYWAY = "Merge anyway"
CLOSE = "Close"
BLOCK_OPTIONS = (
    (
        f"{FIX_FIRST}: an assess item on the PR files the fix's issue, and the factory's own PR ships the bump with the fix. "
        "Nothing is pushed to the bot's branch; the bot closes its PR once the update is on the default branch."
    ),
    (
        f"{MERGE_ANYWAY}: the block is wrong. A pr-approve item on this head follows, and your approval there overrides "
        "the block and lets the bump merge."
    ),
    f"{CLOSE}: close the PR on GitHub yourself. The bot takes that version as declined and opens a PR for the next one.",
)
# The satellite chain (#3978). A chained merge's deploy check is written closed as `CARRIED`,
# with the outcome of the digest PR's check: a run's close as done with one of these
# (factory-board#55, which refuses any other).
CARRIED = "carried"
DEPLOY_OUTCOMES = ("healthy", "unhealthy", "stuck")
# A merge GitHub shows no build of is believed to have none only this long after it:
# `GitHub.build` reads a run GitHub has not created yet as none.
BUILD_GRACE = timedelta(minutes=15)
# The operator's `decision` on a chained merge, once a PR, under these keys (the board's keys
# take no `#` or `/`): its build failed, or no digest PR carried it within `digest_wait`.
CHAIN_BUILD_FAILED = "chain-build-failed"
CHAIN_NO_DIGEST = "chain-no-digest-pr"
CHAIN_KEYS = {CHAIN_BUILD_FAILED: "chain-build", CHAIN_NO_DIGEST: "chain-digest"}
# Its key as `_keyed_pr` reads it: superseded once a digest PR carries the merge (homelab#4140).
CHAIN_KEY = re.compile(r"(chain-build|chain-digest):([^:/#]+):(\d+)")
# The operator's `decision` items on a PR (homelab#4095), the action's `why` and the first part
# of its key: `<why>:<repo>:<pr>`, and `:<revert>` after a reverted version (the board's keys
# take no `#` or `/`). Written once a key; superseded when the fact goes away (`_gone`).
CONTINUATION_LIMIT = "continuation-limit"
FIXABLE_LIMIT = "fixable-limit"
CLOSED_UNMERGED = "closed-unmerged"
REVERTED_VERSION = "reverted-version"
# A digest-only bump pins an image of ours whose attestation has not verified for
# `attestations.WAIT` (homelab#3152): once a head, whose first 12 characters end its key.
UNVERIFIED_IMAGE = "unverified-image"
# The orphaned sweep's limit on a PR (orphan_prs.py, homelab#3662): once a head, as above.
ORPHANED_LIMIT = "orphaned-pr-limit"
# The key an assess run gives its item for the operator about an orphaned PR that references
# no open issue (roles/assess/AGENTS.md).
ORPHANED_KEY = re.compile(r"orphaned:([^:/#]+):(\d+)")
PR_DECISION = "pr-decision"
PR_DECISION_KEY = re.compile(r"(continuation-limit|fixable-limit|closed-unmerged|reverted-version|unverified-image|orphaned-pr-limit):([^:/#]+):(\d+)(?::[0-9a-f]+)?")
TAKE_OVER = (
    "Take it over: finish the PR by hand or in a session on its branch. Once it is ready and green, the factory "
    "reviews and merges it as any other; it sends it back to work no more."
)
CLOSE_IT = "Close it: close the PR on GitHub. Closing this item wakes assess on the issue, which decides what follows."


def _keyed_pr(key: str) -> tuple[str, int] | None:
    """The PR a decision's key names, as (the repo's last name part, number): a block's
    (`BLOCK_KEY`), one of the decisions of homelab#4095 (`PR_DECISION_KEY`) or a chained
    merge's (`CHAIN_KEY`, #3978)."""
    block = BLOCK_KEY.fullmatch(key)
    if block is not None:
        return block.group(1), int(block.group(2))
    other = PR_DECISION_KEY.fullmatch(key) or CHAIN_KEY.fullmatch(key)
    return (other.group(2), int(other.group(3))) if other is not None else None


def _by_pr(items: list[dict[str, Any]], repos: Sequence[str] = ()) -> dict[tuple[str, int], list[dict[str, Any]]]:
    """The items on each PR, by (repo, number). The reconciler's decisions on a PR (a block's,
    #3458, those of homelab#4095 and a chained merge's, #3978) name it by their key alone
    (`_keyed_pr`), whose repo is the last part of one of `repos`' names."""
    found: dict[tuple[str, int], list[dict[str, Any]]] = {}
    names = {name.split("/")[-1]: name for name in repos}
    for item in items:
        fields = item.get("fields") or {}
        # Only with its fields, as every PR item: the rules below read them.
        keyed = _keyed_pr(item.get("key") or "") if item.get("kind") == "decision" and isinstance(item.get("fields"), dict) else None
        if (item.get("subject") or "").startswith("pr ") and "repo" in fields and "number" in fields:
            found.setdefault((fields["repo"], fields["number"]), []).append(item)
        elif item.get("kind") == "assess" and isinstance(fields.get("pr"), dict):
            # An assess item about a PR (the red-CI clock's, or the board's after an
            # unhealthy deploy check) names it under `pr`.
            found.setdefault((fields["pr"].get("repo"), fields["pr"].get("number")), []).append(item)
        elif keyed is not None and keyed[0] in names:
            found.setdefault((names[keyed[0]], keyed[1]), []).append(item)
    return found


def _pr_decision_key(pr: PullRequest, why: str) -> str:
    key = f"{why}:{pr.repo.split('/')[-1]}:{pr.number}"
    if why in (UNVERIFIED_IMAGE, ORPHANED_LIMIT):
        return f"{key}:{pr.head_sha[:12]}"
    return f"{key}:{pr.reverted_by}" if why == REVERTED_VERSION else key


def _pr_decisions(items: list[dict[str, Any]], *whys: str) -> list[dict[str, Any]]:
    """The open decisions of homelab#4095 on the PR the reconciler may take back
    (`takes_back`), of these kinds (the first part of the key)."""
    found = []
    for item in items:
        keyed = PR_DECISION_KEY.fullmatch(item.get("key") or "")
        if keyed is not None and keyed.group(1) in whys and takes_back(item):
            found.append(item)
    return found


def _chain_decisions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The open decisions on a chained merge (`CHAIN_KEY`, #3978) the reconciler may take back
    (`takes_back`)."""
    return [item for item in items if CHAIN_KEY.fullmatch(item.get("key") or "") and takes_back(item)]


def _pr_question(
    pr: PullRequest, why: str, cfg: Config, *, rounds: int = 0, cause: str | None = None, images: Sequence[str] = ()
) -> dict[str, Any]:
    """The `decision` item of homelab#4095 on a PR: what happened, and the courses that follow
    (no option raises a limit). The ticket is the first issue the PR references, if any, so
    its close wakes assess on it; the reconciler reads no answer."""
    name = f"{pr.repo.split('/')[-1]}#{pr.number}"
    head = pr.head_sha[:12]
    if why == CONTINUATION_LIMIT:
        summary = (
            f"{name} went back to work {rounds} times, the continuation limit of {cfg.continuation_limit}, and needs another "
            f"round ({cause}) at {head}. The factory sends it back no more."
        )
        options = [TAKE_OVER, CLOSE_IT]
    elif why == FIXABLE_LIMIT:
        summary = (
            f"The review blocked {name} as fixable {rounds} times, the limit of {cfg.fixable_rounds} rounds, and blocks it "
            f"again at {head}: its comment on the PR says what is left. The factory sends it back no more."
        )
        options = [TAKE_OVER, CLOSE_IT]
    elif why == CLOSED_UNMERGED:
        summary = f"{name} was closed without a merge at {head}. Nothing of it is live, and the factory does nothing more with it."
        options = [
            "Re-open it to the factory: reopen the PR on GitHub. The factory takes it up again from its head, as any open PR.",
            "Leave it closed: closing this item wakes assess on the issue, which decides whether it still needs work.",
        ]
    elif why == ORPHANED_LIMIT:
        summary = (
            f"{name} was assessed {rounds} times at {head} because nothing moved it, and nothing moves it now: no run, no item "
            "of yours and no bot. The factory looks at this head no more."
        )
        options = [TAKE_OVER, CLOSE_IT]
    elif why == UNVERIFIED_IMAGE:
        summary = (
            f"{name} pins a digest whose build is not proven at {head}: {', '.join(images)}. No attestation of ours verified for "
            f"{int(attestations.WAIT.total_seconds() // 60)} minutes, so it gets no verdict and no merge. gh's answer is in pilot's "
            "journal: journalctl --user -u factory-tick, the lines event=attestation."
        )
        options = [
            "Attest it: run the failed attest job of the image's repo again. The factory asks again every few minutes, merges the PR and closes this item.",
            "Approve: approve the PR's head on GitHub. It merges with the digest unverified.",
            f"{CLOSE}: close the PR on GitHub, when the digest is not one our workflow built.",
        ]
    else:
        summary = (
            f"{name} puts back a version that the revert {pr.repo.split('/')[-1]}#{pr.reverted_by} took out in the last 30 days. "
            "It gets no review and no merge until you approve its head."
        )
        options = [
            (
                "Approve: approve the PR's head on GitHub once the version's fault is fixed. It is then reviewed and merged as any "
                "other bump, and this item closes."
            ),
            f"{CLOSE}: close the PR on GitHub. The bot takes the version as declined and opens a PR for the next one.",
        ]
    item: dict[str, Any] = {"kind": "decision", "summary": _single_line(summary, 500), "options": options}
    if pr.issues:
        item["ticket"] = _ticket(pr, cfg)[0]
    return item


def _pr_decision(pr: PullRequest, why: str, cfg: Config, known_keys: frozenset[str], **said: Any) -> list[Action]:
    """The decision of homelab#4095 on the PR as an action under its key, or none while the
    board lists that key (open, or closed within the item lookback): once a key. A key that
    aged out of the lookback while its fact holds is written again."""
    key = _pr_decision_key(pr, why)
    if key in known_keys:
        return []
    item = _pr_question(pr, why, cfg, **said)
    return [Action(PR_DECISION, pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, item=item, item_key=key)]


def _urgent_issues(pipeline_items: list[dict[str, Any]], operator_items: list[dict[str, Any]]) -> frozenset[tuple[str, int]]:
    """The issues an open urgent item on the board is about, as (repo, number): a pipeline
    item, or one of the operator's open items (`list_items`, which lists open ones only)."""
    found: set[tuple[str, int]] = set()
    for item in pipeline_items:
        if item.get("open") and item.get("urgent") is True:
            found |= _tickets(item, {})
    for item in operator_items:
        if item.get("open", True) and item.get("urgent") is True:
            found |= _tickets(item, {})
    return frozenset(found)


def _from_urgent_work(pr: PullRequest, urgent_work: list[dict[str, Any]]) -> bool:
    """The PR came from one of these urgent `work` items: its run closed naming the PR
    (`result.pr`), it is a continuation item on the PR, or it is open on the issue the
    factory's branch `fix/loop-<N>` is for, in the PR's repo (its run is still on it)."""
    branch = FACTORY_BRANCH.fullmatch(pr.head_ref) is not None and pr.author.startswith("app/")
    issue = int(pr.head_ref.removeprefix("fix/loop-")) if branch else None
    for item in urgent_work:
        fields = item.get("fields") or {}
        result = item.get("result")
        named = result.get("pr") if isinstance(result, dict) else None
        if isinstance(named, dict) and (named.get("repo"), named.get("number")) == (pr.repo, pr.number):
            return True
        if (fields.get("repo"), fields.get("number")) == (pr.repo, pr.number):
            return True
        ticket = fields.get("issue") or {}
        if item.get("open") and issue is not None and fields.get("repo") == pr.repo and ticket.get("number") == issue:
            return True
    return False


def _urgent(pr: PullRequest, urgent_issues: frozenset[tuple[str, int]], urgent_work: list[dict[str, Any]], cfg: Config) -> bool:
    """Whether the PR's review, merge and deploy-check items are written urgent (#3460)."""
    return any((cfg.issue_repo, number) in urgent_issues for number in pr.issues) or _from_urgent_work(pr, urgent_work)


def _red_ci_note(pr: PullRequest) -> str:
    """The red-CI assess item's note: the head it is about, and since when it is red. The
    head's first 12 characters in it settle that head: one item a head. A Dependabot PR's
    also says that no rebase is coming from the factory (`_rebase`, homelab#4773)."""
    assert pr.failed_since is not None
    note = f"Red CI on {pr.head_sha[:12]} since {pr.failed_since:%Y-%m-%d %H:%M} UTC: read the failing checks."
    if pr.author == DEPENDABOT:
        note += " Dependabot takes a rebase command only from someone with push access, so the factory cannot ask Dependabot to rebase it."
    return note


def _red_for_a_day(pr: PullRequest, now: datetime | None) -> bool:
    """The head has been red for `RED_CI`, from the earliest failure on it now."""
    return now is not None and pr.checks == "failed" and pr.failed_since is not None and now - pr.failed_since >= RED_CI


def _red_ci(pr: PullRequest, items: list[dict[str, Any]], now: datetime | None) -> dict[str, Any] | None:
    """The assess item for a dependency PR whose head has been red for `RED_CI`, or None:
    once a head, open or closed."""
    if not _red_for_a_day(pr, now):
        return None
    if _assessed_head(items, pr.head_sha):
        return None
    return {"kind": "assess", "pr": {"repo": pr.repo, "number": pr.number}, "note": _red_ci_note(pr)}


def _rebase(pr: PullRequest, now: datetime | None, rebased: Mapping[tuple[str, int], str]) -> bool:
    """A ready Renovate PR is asked to rebase (#3539): red for `RED_CI`, no conflict nor
    one GitHub has not computed yet, its base moved since its failing checks began, and not
    asked before at the base's tip now (`rebased`, the base SHA each PR was asked at). Never
    Dependabot's: it refuses the App's command (homelab#4773)."""
    return (
        pr.author == RENOVATE
        and _red_for_a_day(pr, now)
        and not pr.conflicting
        and not pr.conflict_unknown
        and pr.base_moved
        and pr.base_sha is not None
        and rebased.get((pr.repo, pr.number)) != pr.base_sha
    )


def _assessed_head(items: list[dict[str, Any]], head: str) -> bool:
    """An assess item on the PR, open or closed, names this head in its note (its first 12
    characters, as a word), the red-CI clock's or a block's Fix first: the clock then writes
    none for the head. A Fix first answer asks `_fix_first_written` instead. The orphaned
    sweep's (homelab#3662) counts only while it is open: it files no fix, so once it closed
    the head still gets the item of its own."""
    marker = f" {head[:12]} "
    return any(
        item["kind"] == "assess"
        and (item.get("open") or item.get("reasons") != [ORPHANED])
        and marker in f" {(item.get('fields') or {}).get('note') or ''} "
        for item in items
    )


def _blocked(items: list[dict[str, Any]], pr: PullRequest) -> dict[str, Any] | None:
    """The review the board closed last on the PR's head, when it is a block, or None. A block
    is never carried to another head (`verdicts.carried`)."""
    record = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha, carry=pr)
    return record if record is not None and record["result"].get("verdict") == "block" else None


def _block_key(pr: PullRequest) -> str:
    return f"dependency-block:{pr.repo.split('/')[-1]}:{pr.number}:{pr.head_sha[:12]}"


def _block_decisions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The block decisions on the PR, on any head (`BLOCK_KEY`)."""
    return [item for item in items if item.get("kind") == "decision" and BLOCK_KEY.fullmatch(item.get("key") or "")]


def _block_decision(items: list[dict[str, Any]], pr: PullRequest) -> dict[str, Any] | None:
    """The block decision on the PR's head, open or closed within the item lookback, or None."""
    key = _block_key(pr)
    found = [item for item in _block_decisions(items) if item.get("key") == key]
    return next((item for item in found if item.get("open")), found[0] if found else None)


def _block_head(decision: dict[str, Any]) -> str:
    """The 12 characters of the head a block decision is on, from its key (`BLOCK_KEY`)."""
    keyed = BLOCK_KEY.fullmatch(decision.get("key") or "")
    return keyed.group(3) if keyed is not None else ""


def _answered_for_the_pr(items: list[dict[str, Any]], label: str) -> list[dict[str, Any]]:
    """The block decisions on the PR, on any head, the operator answered with this label, the
    last closed first. Fix first and Close hold for the PR, whichever head they were answered
    on (homelab#4181); Merge anyway is read on the head's own decision alone."""
    found = [item for item in _block_decisions(items) if _block_answer(item) == label]
    return sorted(found, key=lambda item: str(item.get("closed_at") or ""), reverse=True)


def _fix_first_due(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The block decision on the PR, on any head, answered Fix first, whose `assess` item is
    not written yet (`_fix_first_written`), or None. Once an answer: a head the bot moves to
    writes none again."""
    return next((item for item in _answered_for_the_pr(items, FIX_FIRST) if not _fix_first_written(items, _block_head(item))), None)


def _fix_first_said(head: str) -> str:
    """How the note of the assess item a Fix first answer writes starts, with the 12 characters
    of the head the review blocked. The board keeps no reason on that item, so these words alone
    tell it from every other assess item that names the head (homelab#4916)."""
    return f"The review blocked {head} and the operator answered {FIX_FIRST}"


def _fix_first_written(items: list[dict[str, Any]], head: str) -> bool:
    """An assess item on the PR, open or closed, is the one a Fix first answer on this head
    wrote. Another that names the head, as the red-CI clock's or the orphaned sweep's, is not
    (homelab#4916): it was about something else."""
    return any(
        item["kind"] == "assess" and str((item.get("fields") or {}).get("note") or "").startswith(_fix_first_said(head))
        for item in items
    )


def _block_on(items: list[dict[str, Any]], head: str) -> dict[str, Any] | None:
    """The review the board closed last as a block on the PR's head that starts with these
    12 characters, or None (it aged out of the item lookback)."""
    found = [
        item
        for item in items
        if item.get("kind") == "review"
        and not item.get("open")
        and str((item.get("fields") or {}).get("head_sha") or "")[:12] == head
        and (item.get("result") or {}).get("verdict") == "block"
    ]
    return max(found, key=lambda item: str(item.get("closed_at") or ""), default=None)


def _block_answer(decision: dict[str, Any] | None) -> str | None:
    """The option the operator picked on a closed block decision, by its label (`FIX_FIRST`,
    `MERGE_ANYWAY`, `CLOSE`), or None: open, closed without an answer, or an answer that is
    none of the three."""
    if decision is None or decision.get("open") or decision.get("resolution") != ANSWERED:
        return None
    result = decision.get("result") or {}
    text = result.get("answer")
    if not isinstance(text, str) or not text:
        # No text: the option the 1-based index names in the decision's options.
        options = (decision.get("fields") or {}).get("options") or []
        index = result.get("option")
        named = type(index) is int and 1 <= index <= len(options)
        text = str(options[index - 1]) if named else ""
    label = text.split(":", 1)[0].strip()
    return label if label in (FIX_FIRST, MERGE_ANYWAY, CLOSE) else None


def _block_said(record: dict[str, Any]) -> str:
    said = _single_line(str(record["result"].get("summary") or ""), REVIEW_SUMMARY_SHOWN)
    return f"{said.rstrip('.')}." if said else "its comment on the PR says why."


def _block_question(pr: PullRequest, record: dict[str, Any], cfg: Config) -> dict[str, Any]:
    """The `decision` item for a blocked dependency PR's head (#3458): the block's reason
    first, then the three courses (`BLOCK_OPTIONS`). The ticket is the first issue the PR
    references, if any."""
    name = pr.repo.split("/")[-1]
    summary = _single_line(
        f"The review blocked {name}#{pr.number} at {pr.head_sha[:12]}: {_block_said(record)} It is a dependency bump: "
        "the factory fixes what the block names first, it merges anyway, or you close it.",
        500,
    )
    item: dict[str, Any] = {"kind": "decision", "summary": summary, "options": list(BLOCK_OPTIONS)}
    if pr.issues:
        item["ticket"] = _ticket(pr, cfg)[0]
    return item


def _fix_first(pr: PullRequest, head: str, record: dict[str, Any] | None) -> dict[str, Any]:
    """The assess item a block's Fix first writes on the PR (#3458), as the red-CI clock's: its
    note names the head the review blocked (which settles the answer, `_fix_first_written`), which
    may be one the bot has since moved from (homelab#4181), and carries the block's reason
    (`record`, the review that blocked it, when the board still lists it)."""
    said = _block_said(record) if record is not None else "its comment on the PR says why."
    note = _single_line(
        f"{_fix_first_said(head)}: file the issue for the fix, "
        f"which the factory's own PR ships with the bump. The block: {said}",
        500,
    )
    return {"kind": "assess", "pr": {"repo": pr.repo, "number": pr.number}, "note": note}


def _open(items: list[dict[str, Any]], *kinds: str) -> dict[str, Any] | None:
    return next((item for item in items if item["kind"] in kinds and item.get("open")), None)


def _fixable(items: list[dict[str, Any]], pr: PullRequest) -> bool:
    """The review the board closed last on the PR's head is a block the author can fix."""
    record = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha)
    return record is not None and record["result"].get("verdict") == "block" and record["result"].get("block") == "fixable"


def _escalated(items: list[dict[str, Any]], pr: PullRequest) -> str | None:
    """The ID of the decision written by the review the board closed last on the PR's head,
    when that review blocked as `escalate` (#3746), or None."""
    return _escalated_on(items, pr.repo, pr.number, pr.head_sha)


def _escalated_on(items: list[dict[str, Any]], repo: str, number: int, head: str) -> str | None:
    record = verdicts.reviewed(items, repo, number, head)
    result = (record or {}).get("result") or {}
    decision = result.get("decision")
    if result.get("verdict") == "block" and result.get("block") == "escalate" and isinstance(decision, str) and decision:
        return decision
    return None


def _passed(items: list[dict[str, Any]], pr: PullRequest, cfg: Config) -> bool:
    """The PR's head has a passing verdict (homelab#4168): the review the board closed last on
    it passed (or a rebase carried a pass to it, `verdicts.carried`), or, where no review
    closed on it, a mechanical success covers it (`verdicts.mechanical`), as the verdict writer
    has it. An open review, none, or a block is no pass."""
    record = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha, carry=pr)
    if record is not None:
        return record["result"].get("verdict") == "pass"
    return verdicts.mechanical(pr, cfg) is not None


def _review_open_on_head(items: list[dict[str, Any]], pr: PullRequest) -> bool:
    return any(item["kind"] == "review" and item.get("open") and item["fields"].get("head_sha") == pr.head_sha for item in items)


def _reviewable(pr: PullRequest, cfg: Config) -> bool:
    """A head a review item may be written for, as far as the PR's own state goes: open and
    ready, green, without a conflict, not approved by the operator, and not a dependency
    bot's (the operator's approval overrides a bot PR's block)."""
    return (
        pr.state == "open"
        and not pr.is_draft
        and pr.checks == "green"
        and not pr.conflicting
        and cfg.operator not in pr.approved_by
        and pr.author not in DEPENDENCY_AUTHORS
    )


def _answered(items: list[dict[str, Any]], pr: PullRequest, answered: dict[str, dict[str, Any]]) -> bool:
    """The decision of the escalate block closed last on the PR's head was read (`answered`,
    by ID) and is closed as answered. The resolution is set only at the close, so an answer
    without `open` counts as closed."""
    decision = _escalated(items, pr)
    read = answered.get(decision) if decision is not None else None
    return read is not None and not read.get("open") and read.get("resolution") == ANSWERED


def decisions_to_read(
    prs: list[PullRequest], pipeline_items: list[dict[str, Any]], operator_items: list[dict[str, Any]], cfg: Config
) -> list[str]:
    """The decisions a pass reads with `get_item` (#3746): each one an `escalate` block wrote
    on an open PR's head, where a review could be written (`_reviewable`) and none is open,
    and that is no longer among the operator's open items. The board lists a run's decision
    only while it is open, so its close can't be seen any other way. One still open is not
    read: it is not answered yet."""
    still_open = {str(item.get("id")) for item in operator_items if item.get("open", True)}
    by_pr = _by_pr(pipeline_items)
    found = []
    for pr in prs:
        if not _reviewable(pr, cfg):
            continue
        items = by_pr.get((pr.repo, pr.number), [])
        decision = _escalated(items, pr)
        if decision is not None and decision not in still_open and not _review_open_on_head(items, pr):
            found.append(decision)
    return sorted(set(found))


class ItemReader(Protocol):
    async def get_item(self, item_id: str) -> dict[str, Any]: ...


async def read_decisions(board: ItemReader, ids: list[str]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Each decision as the board answers it, by ID, and the errors: a read that fails leaves
    its decision out (no review is written for it in this pass) and does not stop the rest."""
    found: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for decision in ids:
        try:
            found[decision] = await board.get_item(decision)
        except Exception as exc:  # noqa: BLE001 - the board's refusal is the message
            errors.append(f"decision {decision}: get_item: {str(exc)[:200]}")
    return found, errors


# What a review run's kit carries of the decision it follows (#3746): the decision's own
# fields, as the earlier review wrote them, and how the operator closed it.
DECISION_FIELDS = ("summary", "options")
DECISION_CLOSE = ("resolution", "closed_at", "result", "replies")


async def answered_decision(board: ItemReader, pipeline_items: list[dict[str, Any]], item: dict[str, Any]) -> dict[str, Any] | None:
    """The decision a `review` item follows, for its run's `item.json` (`decision`, #3746), or
    None. It follows one when the review the board closed last on the item's head blocked as
    `escalate`, and the decision that review wrote is closed as answered: then the item is
    the reconciler's `decision-answered` review. The decision is read with `get_item` at the
    start, since the board lists a run's decision only while it is open; a read that fails
    raises, and the start is released. The answer's fields are taken as the board answers
    them: `result` holds the option picked and the operator's text."""
    fields = item.get("fields") or {}
    if item.get("kind") != "review":
        return None
    decision = _escalated_on(pipeline_items, fields.get("repo"), fields.get("number"), fields.get("head_sha"))
    if decision is None:
        return None
    read = await board.get_item(decision)
    if read.get("open") or read.get("resolution") != ANSWERED:
        return None
    own = read.get("fields") or {}
    found: dict[str, Any] = {"id": decision}
    for name in DECISION_FIELDS:
        value = own.get(name, read.get(name))
        if value is not None:
            found[name] = value
    for name in DECISION_CLOSE:
        if read.get(name) is not None:
            found[name] = read[name]
    return found


async def operator_dones(board: ItemReader, pipeline_items: list[dict[str, Any]], item: dict[str, Any]) -> list[dict[str, str]]:
    """When the operator marked Done each item whose Done made a part of a deploy check's merge
    live (homelab#4833), for its run's `item.json` (`operator_done`), the earliest first: `part`,
    a module the check names in `hand_applied`, `pilot` for the bootstrap's item or `silhouette`
    for its Terraform's, and `done_at` in UTC. Found by the keys the reconciler wrote them under.
    The check does not name `silhouette`, a `cluster_applied` module: the run looks for that
    change itself, and only dates it from the Done (homelab#4837). The home cluster's `talos` is
    not given. One still open in the pass's read was closed since, or the check could not start:
    it is read again with `get_item`, and a read that fails raises, so the start is released. An
    item that aged out of the lookback, or was closed any other way, gives none: the role then
    dates the part from the merge."""
    fields = item.get("fields") or {}
    repo, number = fields.get("repo"), fields.get("number")
    if item.get("kind") != "deploy-check" or not isinstance(repo, str) or type(number) is not int:
        return []
    modules = (*(fields.get("hand_applied") or ()), SILHOUETTE)
    parts = {_apply_key(repo, number, module): ("terraform-apply", module) for module in modules}
    parts[_bootstrap_key(repo, number)] = (MANUAL, PILOT)
    found: dict[str, datetime] = {}
    for listed in pipeline_items:
        kind, part = parts.get(listed.get("key") or "", (None, None))
        if part is None or listed.get("kind") != kind:
            continue
        waited = await board.get_item(listed["id"]) if listed.get("open") else listed
        at = _aware(waited.get("closed_at"))
        if waited.get("open") or waited.get("resolution") != "done" or at is None:
            continue
        found[part] = max(at, found.get(part, at))
    return [
        {"part": part, "done_at": at.astimezone(UTC).isoformat(timespec="seconds")}
        for part, at in sorted(found.items(), key=lambda done: (done[1], done[0]))
    ]


def _rounds(items: list[dict[str, Any]]) -> int:
    """The PR's continuation items for a fixable review, superseded ones included."""
    return sum(item["kind"] == "work" and (item.get("fields") or {}).get("cause") == "review-block" for item in items)


def _settled(items: list[dict[str, Any]], kind: str, head: str, cause: str | None = None) -> bool:
    """An item of this kind for this head (and cause) is open, or closed with a result."""
    for item in items:
        fields = item["fields"]
        if item["kind"] != kind or fields.get("head_sha") != head:
            continue
        if cause is not None and fields.get("cause") != cause:
            continue
        if item.get("open") or item.get("resolution") in SETTLED:
            return True
    return False


def _code_owned(pr: PullRequest, owners: str) -> list[str]:
    """The CODEOWNERS patterns the diff touches. Past the first 100 changed paths the rest
    is unknown: such a PR counts as code-owned."""
    return codeowners.owned(owners, pr.files) or ([] if pr.files_complete else ["over 100 changed files"])


def _approve_every(pr: PullRequest, cfg: Config) -> bool:
    """Every PR here needs the operator's approval of its head: `[merge] approve_every_pr`,
    or the repo's own (factory-board, whose gate must not rest on its own CODEOWNERS)."""
    return cfg.approve_every_pr or any(repo.name == pr.repo and repo.approve_every_pr for repo in cfg.repos)


def _needs_approval(pr: PullRequest, owners: str, cfg: Config) -> bool:
    return bool(_code_owned(pr, owners)) or _approve_every(pr, cfg)


def _session_bump(pr: PullRequest, repo: Repo) -> bool:
    """A bump that rolls out through an apply (the `dependency-upgrades` skill's types B to E):
    the operator's interactive session merges it, digest-only or not (#3001, "Dependency and
    bot PRs"). Past the first 100 changed paths the rest is unknown: such a PR counts as one."""
    if not pr.files_complete:
        return True
    return bool(repo.session_paths) and any(path.startswith(repo.session_paths) for path in pr.files)


def merge_block(pr: PullRequest, items: list[dict[str, Any]], owners: str, cfg: Config) -> str | None:
    """Why the factory may not merge this PR at its head, or None when it may. `items` are
    the board's items on this PR. The reconciler asks before it writes a `merge` item and to
    supersede one; the merge script asks again on its own fresh read of the PR. Every
    condition is a fact: the PR's body is never read."""
    if pr.state != "open":
        return pr.state
    repo = next((repo for repo in cfg.repos if repo.name == pr.repo and repo.merge), None)
    if repo is None:
        return "repo-not-merged"
    bot = pr.author in DEPENDENCY_AUTHORS
    if (pr.author not in cfg.trusted_authors and not bot) or pr.from_fork:
        return "untrusted-author"
    if bot and _session_bump(pr, repo):
        return "dependency-session"
    if bot and pr.reverted_by is not None and cfg.operator not in pr.approved_by:
        # A merge item queued before the revert merged stops here (the revert rule).
        return "reverted-version"
    digests = verdicts.dependency_digests(pr)
    if digests and cfg.operator not in pr.approved_by and attestations.unverified(pr, cfg):
        # Before the verdict and whatever a review says: only the approval stands in for it.
        return UNVERIFIED_IMAGE
    if pr.is_draft:
        return "not-ready"
    if pr.checks != "green":
        return f"checks-{pr.checks}"
    if pr.conflicting:
        return "conflict"
    if pr.verdict != "success":
        return "no-verdict"
    # The status alone is not enough: anything running as `core` can write one. The board
    # has to hold the review that passed this commit (what the tripwire compares, too), or,
    # where no review closed on it, the head has to be a digest-only dependency PR: the rule
    # recomputed from this read is the record behind the verdict writer's success. A review
    # that closed on the head counts over the rule, as it does for the writer.
    # On any PR the operator's approval of the head overrides a review's block, and where no
    # review closed on the head it is the head's record (#3737 for a bot's PR, homelab#4152
    # for every other): the approval is the verdict, as it is for the status
    # (`verdicts.mechanical`), so the status and the merge agree.
    # A pass a rebase kept counts as the head's own (verdicts.carried, #3520).
    record = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha, carry=pr)
    overridden = cfg.operator in pr.approved_by
    if (record is None and not digests and not overridden) or (
        record is not None and record["result"]["verdict"] != "pass" and not overridden
    ):
        return "no-review-record"
    # A bot's bump that is not digest-only also needs the approval when it is a major (or its
    # type can't be read) or a `manual-review` rule holds it: a passed review is enough only
    # for a patch or a minor (dependencies.operator_approves).
    held = bot and not digests and dependencies.operator_approves(pr) is not None
    if (held or _needs_approval(pr, owners, cfg)) and cfg.operator not in pr.approved_by:
        return "not-approved"
    for item in items:
        if item["kind"] == "pr-merge" and item["fields"].get("head_sha") == pr.head_sha:
            # The merge script's own item says GitHub refused this head; anyone else's says
            # the operator was asked to merge it.
            return "refused" if item.get("held_by") == RECONCILER else "operator-merges"
    if _open(items, *PR_ITEM_KINDS) is not None:
        return "operator-item"
    # Last, so that it shows only when everything else holds: a merge item's supersede
    # ignores it (#3497), and must not miss a condition that did stop holding.
    if pr.conflict_unknown:
        return CONFLICT_UNKNOWN
    return None


def _ticket(pr: PullRequest, cfg: Config) -> list[dict[str, Any]]:
    return [{"repo": cfg.issue_repo, "number": number} for number in pr.issues]


def _apply_key(repo: str, number: int, module: str) -> str:
    """The board key of the operator's terraform-apply item for a module a merged PR touches."""
    return f"apply:{repo.split('/')[-1]}:{number}:{module}"


def _bootstrap_key(repo: str, number: int) -> str:
    """The board key of the operator's bootstrap item for a merged PR (`BOOTSTRAP_KEY`)."""
    return f"bootstrap:{repo.split('/')[-1]}:{number}"


def _apply_items(
    pr: PullRequest, applied: tuple[tuple[str, str], ...], cfg: Config
) -> tuple[tuple[str, dict[str, Any]], ...]:
    """The operator's terraform-apply items for the modules a merged PR touches, as (key,
    item), by module; `applied` is the repo's `hand_applied` and `cluster_applied` (prefix,
    module) pairs. The deploy-check waits on them: for a hand-applied module their Done is
    the deploy fact, since nothing at home shows the change (#3312); for a cluster-applied
    one (talos) the run starts once the apply is done, and still looks for the change on the cluster
    (#3857). The key, `apply:<repo>:<pr>:<module>`
    (the tripwire keys' spelling: the board's keys take no `#` or `/`), keeps one open per PR
    and module; the ticket is the first issue the PR references, if any. Only the files the
    read has count: a PR past 100 changed files (`files_complete` false) gets no item for a
    module touched only past that, and its deploy-check polls as before. A Markdown file
    (`*.md`) does not count: Terraform reads none, so a PR whose files under a prefix are all
    Markdown has nothing to apply there (#3389). Every other file counts, since a module can
    read any file through `templatefile` or `file`. The `talos` and `silhouette` items' summaries
    also name their cluster's manifest sync (`MANIFEST_SYNCS`, homelab#4636, homelab#4762)."""
    touched: dict[str, list[str]] = {}
    for prefix, module in applied:
        if any(path.startswith(prefix) and not path.endswith(".md") for path in pr.files):
            touched.setdefault(module, []).append(prefix)
    tickets = _ticket(pr, cfg)
    name = pr.repo.split("/")[-1]
    applies = []
    for module, prefixes in sorted(touched.items()):
        under = ", ".join(prefixes)
        sync = f" {MANIFEST_SYNCS[module]}" if module in MANIFEST_SYNCS else ""
        applies.append((
            _apply_key(pr.repo, pr.number, module),
            {
                "kind": "terraform-apply",
                "ticket": tickets[0] if tickets else None,
                "summary": f"{name}#{pr.number} is merged: apply {module}.{sync} Its deploy check waits on this item's Done.",
                "module": module,
                "pr": {"repo": pr.repo, "number": pr.number},
                "expected_plan": f"The change of {name}#{pr.number} under {under}; anything else in the plan is drift to read first.",
            },
        ))
    return tuple(applies)


def _bootstrap_items(pr: PullRequest, repo: Repo, cfg: Config) -> tuple[tuple[str, dict[str, Any]], ...]:
    """The operator's `manual` item to run pilot's bootstrap again, as (key, item), when a merged
    PR changes a file pilot runs from an installed copy (`Repo.installs`, homelab#4818), or none.
    The deploy-check waits on it: its Done is the deploy fact, since no run can see pilot's
    copies. The key, `bootstrap:<repo>:<pr>`, keeps one open a PR; the ticket is the first issue
    the PR references, if any. A change to the rooms (`ROOMS`) also needs their images built
    again: `just rebuild-rooms` pulls, runs the bootstrap and builds them. As for an apply item,
    only the files the read has count."""
    installed = [path for path in pr.files if repo.installs(path)]
    if not installed:
        return ()
    name = pr.repo.split("/")[-1]
    summary = (
        f"{name}#{pr.number} is merged and changes what pilot runs from an installed copy: on pilot, pull ~/src/homelab "
        "and re-run ucore/pilot-bootstrap.sh."
    )
    command = "git -C ~/src/homelab pull --ff-only && ~/src/homelab/ucore/pilot-bootstrap.sh"
    if rooms := sorted({root for path in installed for root in ROOMS if path.startswith(root)}):
        summary += f" It changes {rooms[0]}, so run `just rebuild-rooms` there: it does both, then rebuilds the room images."
        command = "cd ~/src/homelab && just rebuild-rooms"
    item: dict[str, Any] = {
        "kind": MANUAL,
        "summary": f"{summary} Its deploy check waits on this item's Done.",
        "command": command,
        "machine": "pilot",
    }
    if pr.issues:
        item["ticket"] = _ticket(pr, cfg)[0]
    return ((_bootstrap_key(pr.repo, pr.number), item),)


def _bot(pr: PullRequest, cfg: Config) -> bool:
    """A dependency bot's PR the reconciler acts on: not from a fork, its author not ignored."""
    return pr.author in DEPENDENCY_AUTHORS and not pr.from_fork and pr.author not in cfg.ignored_authors


def _session_key(pr: PullRequest) -> str:
    """The board key of a bump's `session` item, `dependency-session:<repo>:<pr>` (the board's
    keys take no `#` or `/`): one a PR."""
    return f"dependency-session:{pr.repo.split('/')[-1]}:{pr.number}"


def _operator_waits(*lists: list[dict[str, Any]], repos: Sequence[str] = ()) -> dict[tuple[str, int], list[dict[str, Any]]]:
    """The open operator items a merged PR may wait on, by PR: those its deploy check waits on
    (`WAIT_KINDS`), the bootstrap's `manual` item among them (homelab#4818), and its `session`
    item (#3738). A `terraform-apply` names its PR under `fields.pr`, the board's decision
    after two failed runs has the deploy check's subject (`pr <repo>#<n>`), and a `session` or
    the bootstrap's item only its key (`SESSION_KEY`, `BOOTSTRAP_KEY`), whose repo is the last
    part of one of `repos`' names. Any other `manual` item (the hold's nudge) is no wait. The
    reconciler's own items come with the pipeline's, the rest with the operator's list: one
    item once."""
    found: dict[tuple[str, int], list[dict[str, Any]]] = {}
    seen: set[str] = set()
    names = {name.split("/")[-1]: name for name in repos}
    keys = {SESSION: SESSION_KEY, MANUAL: BOOTSTRAP_KEY}
    for item in (item for items in lists for item in items):
        # The operator's list holds open items only, and may not say so.
        kind = item.get("kind")
        if (kind not in WAIT_KINDS and kind not in keys) or not item.get("open", True) or item.get("id") in seen:
            continue
        seen.add(str(item.get("id")))
        if kind in keys:
            keyed = keys[kind].fullmatch(item.get("key") or "")
            if keyed is not None and keyed.group(1) in names:
                found.setdefault((names[keyed.group(1)], int(keyed.group(2))), []).append(item)
            continue
        fields = item.get("fields") or {}
        named = fields.get("pr")
        subject = PR_SUBJECT.fullmatch(item.get("subject") or "")
        if isinstance(named, dict) and isinstance(named.get("number"), int):
            found.setdefault((named.get("repo"), named["number"]), []).append(item)
        elif subject is not None:
            found.setdefault((subject.group(1), int(subject.group(2))), []).append(item)
    return found


def _created(item: dict[str, Any]) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(item.get("created_at")))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _waited(waits: Sequence[dict[str, Any]], now: datetime | None) -> bool:
    """An open operator item a merged PR's deploy check waits on is `OPERATOR_WAIT` old or
    more. One whose creation can't be read counts as new: the merge lane holds."""
    if now is None:
        return False
    return any(at is not None and now - at >= OPERATOR_WAIT for at in map(_created, waits))


def _in_flight(
    pr: PullRequest,
    items: list[dict[str, Any]],
    waits: Sequence[dict[str, Any]] = (),
    now: datetime | None = None,
    waits_for_digest: bool = False,
) -> bool:
    """A dependency PR between its merge item and a closed deploy check: it holds its repo's
    merge lane (#3001, "One at a time"; since #4038 the merges alone, so that a deploy check
    blames the right bump). Open: an open `merge` or `pr-merge` item on its head. Its review,
    its pr-approve item and its block decision hold no other bump. Merged: no deploy-check
    yet, or an open one, unless that one has waited `OPERATOR_WAIT` on the operator (`waits`,
    the PR's open decision, terraform-apply or bootstrap items; #3413): then the repo's next bump may
    merge, and its deploy check names this one beside its own (`alongside`). A merged one
    whose own `session` item is open (in `waits`, #3738) is not in flight from the first
    pass: the session has not rolled it out, so nothing of it is live to blame, and its
    deploy check starts only on the item's Done. Items on a head the PR has left count for
    nothing: this pass supersedes them. A merged one with no deploy check that
    `waits_for_digest` (a bump in the issue repo that changes a chained image's
    `docker/<image>/`, #3978) is not in flight: its check waits for the digest PR, a bump in
    the same repo, which would otherwise never merge; that PR's own check judges both."""
    if pr.state == "open":
        on_head = [item for item in items if item["fields"].get("head_sha") == pr.head_sha]
        return _open(on_head, *IN_FLIGHT_KINDS) is not None
    if pr.state == "merged":
        # An open assess item on it: its deploy check was unhealthy, and assess has not yet
        # filed the issue whose hold takes over (`dependencies.holds`).
        if _open(items, "assess") is not None:
            return True
        if any(item.get("kind") == SESSION for item in waits):
            return False
        checks = [item for item in items if item["kind"] == "deploy-check"]
        if not checks:
            return not waits_for_digest
        return any(item.get("open") for item in checks) and not _waited(waits, now)
    return False


def _stopped(pr: PullRequest, items: list[dict[str, Any]]) -> bool:
    """A dependency PR in flight (`_in_flight`) that an incident's pause stops where it is,
    when it is not the fix's (homelab#4654): open, since the merge script leaves its `merge`
    item, or merged with a deploy check that is not written or that no run holds, since no
    run may claim it. One whose check a run holds is being checked, and one with an open
    assess item was found unhealthy: its repo is about to be held, and a held repo stays so."""
    if pr.state == "open":
        return True
    if _open(items, "assess") is not None:
        return False
    return not any(item["kind"] == "deploy-check" and item.get("open") and item.get("held_by") is not None for item in items)


def _may_start(pr: PullRequest, items: list[dict[str, Any]], cfg: Config, repo: Repo) -> bool:
    """An open dependency PR that could start now: ready, green, without a conflict, not
    one for an interactive session, and nothing settled on its head yet (a review, a carried
    pass, a merge or a pr-approve item, any pr-merge item). One the operator approved on its
    head starts too, with no review (#3737), but only in a repo the factory merges in:
    elsewhere the operator merges it."""
    head = pr.head_sha
    return (
        pr.state == "open"
        and not pr.is_draft
        and pr.checks == "green"
        and not pr.conflicting
        and (cfg.operator not in pr.approved_by or repo.merge)
        and not _session_bump(pr, repo)
        and pr.reverted_by is None
        and verdicts.reviewed(items, pr.repo, pr.number, head, carry=pr) is None
        and not any(_settled(items, kind, head) for kind in ("review", "merge", "pr-approve"))
        and not any(item["kind"] == "pr-merge" and item["fields"].get("head_sha") == head for item in items)
    )


def _fixing(pr: PullRequest, items: list[dict[str, Any]], fixing: frozenset[tuple[str, int]]) -> bool:
    """The open dependency PR's fix is in flight (#3458): an open issue was filed for it
    (`dependencies.fixing`), an `assess` item on it is still open (a block's Fix first, or
    the red-CI clock's, before assess files the issue), or a block on any of its heads was
    answered Fix first and its assess item is not written yet (`_fix_first_due`,
    homelab#4181: the pass that reads the answer writes it). An `assess` item that a wait
    left (`DATED` among its reasons) fixes nothing and doesn't count (homelab#4889)."""
    return (pr.repo, pr.number) in fixing or _assessing(items) or _fix_first_due(items) is not None


def _assessing(items: list[dict[str, Any]]) -> bool:
    """An `assess` item on the PR is open that is not one a wait left (`DATED`)."""
    return any(item["kind"] == "assess" and item.get("open") and DATED not in (item.get("reasons") or []) for item in items)


def _starts(
    prs: list[PullRequest],
    by_pr: dict[tuple[str, int], list[dict[str, Any]]],
    cfg: Config,
    fixing: frozenset[tuple[str, int]] = frozenset(),
) -> set[tuple[str, int]]:
    """The dependency PRs that may start now, as (repo, number): each one that may start
    (`_may_start`), whatever any other bump of its repo is doing, and in a held repo too
    (#4038, "Review: no lane"). Its review then waits in the board's queue with every other
    review, and the dispatcher's seats bound how many run at once. A PR whose fix is in
    flight (`_fixing`, #3458) does not start, unless the operator approved its head."""
    repos = {repo.name: repo for repo in cfg.repos}
    return {
        (pr.repo, pr.number)
        for pr in prs
        if pr.repo in repos
        and _bot(pr, cfg)
        and _may_start(pr, by_pr.get((pr.repo, pr.number), []), cfg, repos[pr.repo])
        and (cfg.operator in pr.approved_by or not _fixing(pr, by_pr.get((pr.repo, pr.number), []), fixing))
    }


def _merge_lanes(
    prs: list[PullRequest],
    by_pr: dict[tuple[str, int], list[dict[str, Any]]],
    cfg: Config,
    held: frozenset[str] = frozenset(),
    waits: dict[tuple[str, int], list[dict[str, Any]]] | None = None,
    now: datetime | None = None,
    incident: frozenset[tuple[str, int]] = frozenset(),
) -> frozenset[str]:
    """The repos whose merge lane is free (#4038, "Merge: one at a time a repo"): no
    dependency PR there is in flight (`_in_flight`), so a deploy check blames the right bump.
    A merged one whose deploy check has waited `OPERATOR_WAIT` on the operator (`waits`, by
    PR) is not in flight (#3413). No lane is free in a `held` repo: an unhealthy bump's issue
    is open there (`dependencies.holds`). With `incident`, the PRs an incident's pause lets
    merge, the lanes are those as its digest PRs find them (homelab#4654): a bump that is
    none of them and that the pause stops (`_stopped`) is not in flight."""
    waits = waits or {}
    names = {repo.name for repo in cfg.repos}
    busy = set()
    for pr in prs:
        if not _bot(pr, cfg):
            continue
        items = by_pr.get((pr.repo, pr.number), [])
        waits_for_digest = pr.repo == cfg.issue_repo and bool(chain.images(pr, cfg))
        if not _in_flight(pr, items, waits.get((pr.repo, pr.number), ()), now, waits_for_digest=waits_for_digest):
            continue
        if incident and (pr.repo, pr.number) not in incident and _stopped(pr, items):
            continue
        busy.add(pr.repo)
    return frozenset(names - busy - held)


def _one_merge_a_repo(
    actions: list[Action],
    read: Mapping[tuple[str, int], PullRequest],
    cfg: Config,
    free: frozenset[str],
    incident: frozenset[tuple[str, int]] = frozenset(),
    incident_free: frozenset[str] = frozenset(),
) -> list[Action]:
    """The actions with at most one dependency PR's `merge` write a repo (#4038): of the
    bumps `_bot_writes` found ready to merge, the oldest, and only in a repo whose merge lane
    is free (`_merge_lanes`). Under an incident's pause the oldest of the bumps it lets merge
    (`incident`) comes first, in a repo whose lane is free to them (`incident_free`,
    homelab#4654): no other would merge. Every other action, and a merge of any other PR, is
    kept."""

    def bump_merge(action: Action) -> bool:
        found = read.get((action.repo, action.number))
        return action.kind == "merge" and found is not None and _bot(found, cfg)

    ready: dict[str, list[int]] = {}
    for action in filter(bump_merge, actions):
        ready.setdefault(action.repo, []).append(action.number)
    chosen: dict[str, int] = {}
    for repo, numbers in ready.items():
        let_through = [number for number in numbers if (repo, number) in incident]
        if let_through and repo in incident_free:
            chosen[repo] = min(let_through)
        elif repo in free:
            chosen[repo] = min(numbers)
    return [action for action in actions if not bump_merge(action) or chosen.get(action.repo) == action.number]


def _with_carries(action: Action, merges: Mapping[tuple[str, int], tuple[tuple[str, int], ...]]) -> Action:
    """The write of a digest PR's `review` or `deploy-check` item with the merges the PR
    carries in `carries` (homelab#4654), by the digest PR in `merges` (`chain.Links.merges`).
    Every other action, and an item of a PR that carries none, as it is."""
    carried = merges.get((action.repo, action.number), ())
    if action.kind not in CARRIES_KINDS or action.item is None or not carried:
        return action
    return replace(action, item={**action.item, "carries": [{"repo": repo, "number": number} for repo, number in carried[:MAX_CARRIES]]})


def alongside(prs: list[PullRequest], pipeline_items: list[dict[str, Any]], cfg: Config) -> dict[str, list[dict[str, Any]]]:
    """The bumps a dependency PR's deploy check names beside its own (#3413), by the open
    deploy-check item's ID: the repo's other dependency PRs merged before it whose deploy
    check is still open, oldest merge first, as `repo`, `number` and `merge_sha`. Their
    change is live in the check's window and nobody has judged it yet, so a fault there is
    either's. The runner puts the list in the run's `item.json` (`alongside`). A deploy
    check with none is not named here."""
    by_pr = _by_pr(pipeline_items)
    unjudged: list[tuple[datetime, PullRequest, dict[str, Any]]] = []
    for pr in prs:
        if pr.state != "merged" or pr.merged_at is None or pr.merge_sha is None or not _bot(pr, cfg):
            continue
        check = _open(by_pr.get((pr.repo, pr.number), []), "deploy-check")
        if check is not None:
            unjudged.append((pr.merged_at, pr, check))
    unjudged.sort(key=lambda found: (found[0], found[1].number))
    named: dict[str, list[dict[str, Any]]] = {}
    for merged_at, pr, check in unjudged:
        earlier = [
            {"repo": other.repo, "number": other.number, "merge_sha": other.merge_sha}
            for other_merged_at, other, _ in unjudged
            if other.repo == pr.repo and other.number != pr.number and other_merged_at < merged_at
        ]
        if earlier:
            named[check["id"]] = earlier
    return named


def _single_line(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit].rstrip()


def _session_item(pr: PullRequest, cfg: Config) -> tuple[str, dict[str, Any]]:
    """The operator's `session` item for a bump an interactive session merges, as (key,
    item), under its key (`_session_key`)."""
    name = pr.repo.split("/")[-1]
    prompt = f"/dependency-upgrades {pr.number}" if pr.repo == cfg.issue_repo else f"/dependency-upgrades {pr.number} in {pr.repo}"
    item: dict[str, Any] = {
        "kind": "session",
        "summary": (
            f"{name}#{pr.number} is a dependency bump that rolls out through an apply (an infra window or the "
            "workstation), or changes over 100 files: the factory doesn't merge it. Mark this Done once the "
            "session has merged and rolled it out, or closed it."
        ),
        "prompt": prompt,
    }
    if pr.issues:
        item["ticket"] = _ticket(pr, cfg)[0]
    return _session_key(pr), item


def _bot_approval(pr: PullRequest, items: list[dict[str, Any]], owners: str, cfg: Config) -> str | None:
    """Why a dependency PR's head goes to the operator, as the pr-approve item's summary, or
    None. A digest-only one only for a code-owned path, before any review (it gets none); any
    other only once a review closed on the head (or its pass carried to it, #3520), and
    then carrying what the review said: for a major, a `manual-review` hold, a code-owned
    path, or the review's block."""
    patterns = _code_owned(pr, owners)
    reasons = []
    if patterns:
        shown = ", ".join(patterns[:3]) + (f" and {len(patterns) - 3} more" if len(patterns) > 3 else "")
        reasons.append(f"it changes code-owned paths ({shown})")
    elif _approve_every(pr, cfg):
        reasons.append("every PR merges only with the approval")
    if verdicts.dependency_digests(pr):
        if attestations.unverified(pr, cfg):
            # The approval would merge it unverified: asked once it verified, or in its decision.
            return None
        return f"A digest-only dependency bump: {reasons[0]}, so it merges only with the operator's approval of this head." if reasons else None
    record = verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha, carry=pr)
    if record is None:
        return None
    held = dependencies.operator_approves(pr)
    if held == dependencies.MAJOR:
        reasons.append("it is a major update, or its type can't be read from its update: label or title")
    elif held == dependencies.MANUAL_REVIEW:
        reasons.append("a renovate.json rule holds it (manual-review)")
    blocked = record["result"].get("verdict") == "block"
    if blocked:
        reasons.append("the review blocked it")
    if not reasons:
        return None
    said = _single_line(str(record["result"].get("summary") or ""), REVIEW_SUMMARY_SHOWN)
    review = f" The review: {said}" if said else ""
    return _single_line(f"A dependency bump that merges only with the operator's approval of this head: {'; '.join(reasons)}.{review}", 500)


def _bot_writes(
    pr: PullRequest,
    items: list[dict[str, Any]],
    cfg: Config,
    owners: str,
    *,
    review: dict[str, Any] | None,
    approve: dict[str, Any] | None,
    merge: dict[str, Any] | None,
    block: str | None,
    start: bool,
    known_keys: frozenset[str],
    now: datetime | None = None,
    urgent: bool = False,
    fixing: bool = False,
    rebased: Mapping[tuple[str, int], str] | None = None,
) -> list[Action]:
    """The items for a ready dependency PR (#3001, "Dependency and bot PRs"): a `session` item
    once for a bump an interactive session merges; else nothing while it conflicts (the bot
    rebases it); a `decision` (`reverted-version`, once a revert) and nothing else while
    it puts back a version a recent revert took out and the operator hasn't approved it; a
    `bot-rebase` action when a red Renovate head's base moved (`_rebase`, #3539), beside the rest; a `review` item when it may start and is neither digest-only nor
    approved by the operator on its head (#3737); a `pr-approve`
    item when its head needs the operator (`_bot_approval`), as soon as a review closed on it
    or, digest-only, when it may start (#4038: no lane), except that a head the review
    blocked gets a `decision` first (`_block_question`, #3458) and its pr-approve item only
    once the operator answers Merge anyway on that head, and an `assess` item on the PR once
    they answer Fix first on any of its heads (`_fix_first`, homelab#4181), and nothing at all
    once they answer Close on any of them, unless they approve its head; and its `merge` item
    when `merge_block` lets it, which the caller keeps only for the oldest such bump of a repo
    whose merge lane is free
    (`_one_merge_a_repo`). `fixing`: its fix is in flight (`_fixing`, #3458), so no review, no
    block decision and, unless the operator approved its head, no merge item is written for it."""

    def act(kind: str, why: str, **more: Any) -> Action:
        return Action(kind, pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, **more)

    repo = next(repo for repo in cfg.repos if repo.name == pr.repo)
    if _session_bump(pr, repo):
        key, item = _session_item(pr, cfg)
        return [] if key in known_keys else [act("session", "dependency-session", item=item, item_key=key)]
    # Nothing while it conflicts (the bot rebases it), or while the read left its head
    # unsettled (#3402): the next read has the facts for the head the branch is at.
    if pr.conflicting or pr.head_unsettled:
        return []
    if pr.reverted_by is not None and cfg.operator not in pr.approved_by:
        # It puts back a version a recent revert took out: the operator decides, and their
        # approval on GitHub is the answer that lets it go on (homelab#4095: once a revert).
        return _pr_decision(pr, REVERTED_VERSION, cfg, known_keys)
    if cfg.operator not in pr.approved_by and _answered_for_the_pr(items, CLOSE):
        # Close holds for the PR, whichever head it was answered on (homelab#4181): nothing
        # more for it. The operator's approval of its head still overrides the block.
        return []
    actions = []
    if pr.unverified_since is not None and now is not None and now - pr.unverified_since >= attestations.WAIT:
        images = attestations.unverified(pr, cfg)
        if images and verdicts.dependency_digests(pr) and cfg.operator not in pr.approved_by:
            actions += _pr_decision(pr, UNVERIFIED_IMAGE, cfg, known_keys, images=images)
    if _rebase(pr, now, rebased or {}):
        # A write to GitHub, by `ask_rebases`: the base it asks at is kept, once a base SHA.
        actions.append(act(BOT_REBASE, "base-moved", item={"author": pr.author, "base_sha": pr.base_sha}))
    red = _red_ci(pr, items, now)
    if red is not None:
        return [*actions, act("assess-pr", "red-ci", item=red)]
    stage = {"repo": pr.repo, "number": pr.number, "head_sha": pr.head_sha}
    approved = cfg.operator in pr.approved_by
    # The operator is asked once a review closed on the head (or its pass carried to it), or,
    # digest-only, when it may start: whatever any other bump of the repo is doing (#4038).
    going = start or verdicts.reviewed(items, pr.repo, pr.number, pr.head_sha, carry=pr) is not None
    # The operator's approval of the head is its verdict (#3737): no review run asks again.
    if start and not verdicts.dependency_digests(pr) and not approved and review is None and not fixing:
        actions.append(act("review", "dependency", item={"kind": "review", **stage}, urgent=urgent))
    rejected = any(
        item["kind"] == "pr-approve" and item.get("resolution") == "rejected" and item["fields"]["head_sha"] == pr.head_sha
        for item in items
    )
    # A block asks the operator what to do about it (#3458): a `decision` once a head, and
    # its pr-approve item only once they answer Merge anyway on that head.
    blocked = _blocked(items, pr)
    decision = _block_decision(items, pr)
    answer = _block_answer(decision)
    due = _fix_first_due(items)
    if due is not None and not _assessing(items):
        # Fix first on any head of the PR (homelab#4181), once an answer: assess files the
        # fix's issue; nothing goes to the bot's branch, so no work item. While another assess
        # item is open the board would keep that one's note, so the answer waits for its close,
        # still due (homelab#4916). A dated one is written into: that makes it due at once.
        head = _block_head(due)
        actions.append(act("assess-pr", "fix-first", item=_fix_first(pr, head, _block_on(items, head))))
    asks = going and pr.checks == "green" and not approved and approve is None and not rejected
    if asks and blocked is not None and answer != MERGE_ANYWAY:
        # None while the fix is in flight: a head the bot moved meanwhile has the same fault.
        if decision is None and _block_key(pr) not in known_keys and not fixing:
            question = _block_question(pr, blocked, cfg)
            actions.append(act("block-decision", "review-block", item=question, item_key=_block_key(pr)))
    elif asks:
        summary = _bot_approval(pr, items, owners, cfg)
        if summary is not None:
            item = {"kind": "pr-approve", **stage, "machine": "browser", "summary": summary}
            if pr.issues:
                item["ticket"] = _ticket(pr, cfg)[0]
            actions.append(act("pr-approve", "dependency", item=item))
    # Ready to merge: the caller keeps it only in the repo's free merge lane (`_one_merge_a_repo`).
    if block is None and merge is None and (approved or not fixing):
        actions.append(act("merge", "passed-and-green", item={"kind": "merge", **stage}, urgent=urgent))
    return actions


def _decide_open(
    pr: PullRequest,
    items: list[dict[str, Any]],
    cfg: Config,
    owners: str,
    *,
    start: bool = False,
    known_keys: frozenset[str] = frozenset(),
    now: datetime | None = None,
    urgent: bool = False,
    rerunning: frozenset[str] = frozenset(),
    answered: dict[str, dict[str, Any]] | None = None,
    fixing: frozenset[tuple[str, int]] = frozenset(),
    rebased: Mapping[tuple[str, int], str] | None = None,
) -> list[Action]:
    """`start`: this dependency PR may start now (`_starts`): its review, or digest-only its
    pr-approve item. A bump's merge item is the caller's to keep (`_one_merge_a_repo`). `known_keys`:
    the keys of the board's items, open or closed within the lookback. `urgent`: its review
    and merge items are written urgent (`_urgent`). `rerunning`: the heads this pass runs
    again (`reruns`), whose failed check gets no continuation yet. `answered`: the decisions
    this pass read (`read_decisions`), by ID. `fixing`: the PRs whose fix's issue is open
    (`dependencies.fixing`, #3458). `rebased`: the base SHA each Renovate PR was last asked
    to rebase at (`asked_rebases`)."""
    answered = answered or {}

    def act(kind: str, why: str, **more: Any) -> Action:
        return Action(kind, pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, **more)

    actions = []
    ready = not pr.is_draft
    approved = cfg.operator in pr.approved_by
    bot = _bot(pr, cfg)
    trusted = (pr.author in cfg.trusted_authors and not pr.from_fork) or bot

    review = _open(items, "review")
    if review is not None and review.get("held_by") is None:
        gone = (
            "head-moved" if review["fields"]["head_sha"] != pr.head_sha
            else "not-ready" if not ready
            else "approved" if approved
            else "checks-failed" if pr.checks == "failed"
            # A review of the same change closed as pass after this one was written: a
            # rebase during that run (#3520).
            else "carried" if verdicts.carried(items, pr) is not None
            else None
        )
        if gone:
            actions.append(act("supersede", gone, item_id=review["id"]))
            review = None
    work = _open(items, "work")
    if work is not None and work.get("held_by") is None:
        cause = work["fields"]["cause"]
        # A conflict GitHub has not computed yet (`UNKNOWN`) keeps the rebase: only a
        # MERGEABLE read of the head ends its cause (#3497).
        still = ready and (
            (cause == "conflict" and (pr.conflicting or pr.conflict_unknown))
            or (cause == "failed-check" and pr.checks == "failed")
            or (cause == "review-block" and _fixable(items, pr))
        )
        if work["fields"]["head_sha"] != pr.head_sha or not still:
            why = "head-moved" if work["fields"]["head_sha"] != pr.head_sha else "cause-gone"
            actions.append(act("supersede", why, item_id=work["id"]))
            work = None
    approve = _open(items, *PR_ITEM_KINDS)
    if approve is not None and approve.get("held_by") == RECONCILER:
        # A pr-merge item (the merge script's, after a refused merge) closes on the merge only.
        if approve["kind"] == "pr-approve" and approved and approve["fields"]["head_sha"] == pr.head_sha:
            actions.append(act("done", "approved", item_id=approve["id"]))
            approve = None
        elif approve["fields"]["head_sha"] != pr.head_sha or not ready:
            why = "head-moved" if approve["fields"]["head_sha"] != pr.head_sha else "not-ready"
            actions.append(act("supersede", why, item_id=approve["id"]))
            approve = None
        elif approve["kind"] == "pr-approve" and pr.author not in DEPENDENCY_AUTHORS and _blocked(items, pr) is not None:
            # A review that blocked the head the item is on (homelab#4168): the approval it asks
            # for can't lead to a merge. A bot's item after Merge anyway asks on a block on purpose.
            actions.append(act("supersede", "review-block", item_id=approve["id"]))
            approve = None
        elif approve["kind"] == "pr-approve" and pr.conflicting:
            # Nor can an approval of a head that conflicts, a bot's too (homelab#4774): resolving
            # the conflict moves the head. An UNKNOWN read is no conflict and leaves it (#3497).
            actions.append(act("supersede", "conflict", item_id=approve["id"]))
            approve = None
    for asked in filter(takes_back, _block_decisions(items)):
        # A block's decision (#3458), taken back when the head moves (homelab#4181), so a PR has
        # one open, and on the approval of its head, which overrides the block. Superseded then
        # too, not done: the reconciler answers nothing for the operator (homelab#4432). One a
        # draft keeps: its answer still holds.
        if asked.get("key") != _block_key(pr):
            actions.append(act("supersede", "head-moved", item_id=asked["id"]))
        elif approved:
            actions.append(act("supersede", "approved", item_id=asked["id"]))
    # The decisions of homelab#4095 whose fact went away on an open PR: it was reopened, or
    # the operator approved the version a revert took out.
    for asked in _pr_decisions(items, CLOSED_UNMERGED):
        actions.append(act("supersede", "reopened", item_id=asked["id"]))
    for asked in _pr_decisions(items, REVERTED_VERSION) if approved else ():
        actions.append(act("supersede", "approved", item_id=asked["id"]))
    for asked in _pr_decisions(items, ORPHANED_LIMIT):
        if asked.get("key") != _pr_decision_key(pr, ORPHANED_LIMIT):
            actions.append(act("supersede", "head-moved", item_id=asked["id"]))
    for asked in _pr_decisions(items, UNVERIFIED_IMAGE):
        gone = (
            "head-moved" if asked.get("key") != _pr_decision_key(pr, UNVERIFIED_IMAGE)
            else "approved" if approved
            else "verified" if not attestations.unverified(pr, cfg)
            else None
        )
        if gone:
            actions.append(act("supersede", gone, item_id=asked["id"]))
    # Asked without the items this pass closes: an approval that closes its pr-approve item
    # lets the merge item be written in the same pass.
    closing = {action.item_id for action in actions}
    block = merge_block(pr, [item for item in items if item.get("id") not in closing], owners, cfg)
    merge = _open(items, "merge")
    if merge is not None and merge.get("held_by") is None:
        gone = "head-moved" if merge["fields"]["head_sha"] != pr.head_sha else block
        # An UNKNOWN read alone leaves it: the next decided read settles it (#3497).
        if gone and gone != CONFLICT_UNKNOWN:
            actions.append(act("supersede", gone, item_id=merge["id"]))
            merge = None

    if not trusted:
        # Nothing new for a stranger's or a fork's PR, a decision included (homelab#3940).
        return actions
    if not ready:
        return actions
    if bot:
        return actions + _bot_writes(
            pr, items, cfg, owners, review=review, approve=approve, merge=merge, block=block, start=start, known_keys=known_keys, now=now,
            urgent=urgent, fixing=_fixing(pr, items, fixing), rebased=rebased,
        )

    stage = {"repo": pr.repo, "number": pr.number, "head_sha": pr.head_sha}
    # A head a mechanical verdict covers (a handoff, #3469) needs no review run.
    reviewable = (
        pr.checks == "green"
        and not pr.conflicting
        and not approved
        and review is None
        # A rebase that left the change as it was keeps its pass: no new run (#3520).
        and verdicts.carried(items, pr) is None
        and verdicts.mechanical(pr, cfg) is None
    )
    if reviewable and not _settled(items, "review", pr.head_sha):
        actions.append(act("review", "ready-and-green", item={"kind": "review", **stage}, urgent=urgent))
    elif reviewable and not _review_open_on_head(items, pr) and _answered(items, pr, answered):
        # The operator answered the decision the head's escalate block wrote (#3746): the
        # same head is reviewed again, and that review decides.
        actions.append(act("review", DECISION_ANSWERED, item={"kind": "review", **stage}, urgent=urgent))

    if pr.author.startswith("app/") and FACTORY_BRANCH.fullmatch(pr.head_ref) and work is None:
        cause = (
            "conflict" if pr.conflicting
            # A head run again in this pass waits for that run: a flake is no work (#3416).
            else None if pr.checks == "failed" and pr.head_sha in rerunning
            else "failed-check" if pr.checks == "failed"
            else "review-block" if _fixable(items, pr)
            else None
        )
        if cause and not _settled(items, "work", pr.head_sha, cause):
            # Superseded ones count too: each was a round the PR went back for.
            continued = sum(item["kind"] == "work" for item in items)
            if continued >= cfg.continuation_limit:
                actions += _pr_decision(pr, CONTINUATION_LIMIT, cfg, known_keys, rounds=continued, cause=cause)
            elif cause == "review-block" and _rounds(items) >= cfg.fixable_rounds:
                # The tuning register's cap that ended the ticket: the review's rounds.
                actions += _pr_decision(pr, FIXABLE_LIMIT, cfg, known_keys, rounds=_rounds(items))
            else:
                actions.append(act("work", cause, item={"kind": "work", **stage, "cause": cause}))

    # The operator is asked only once the head has a passing verdict (homelab#4168), and only on a
    # read that says it does not conflict (homelab#4774). Not on UNKNOWN either: a conflicting
    # head reads that after each trunk push, so its item would come and go at every one.
    mergeable = not pr.conflicting and not pr.conflict_unknown
    if pr.checks == "green" and mergeable and not approved and approve is None and _passed(items, pr, cfg):
        patterns = _code_owned(pr, owners)
        rejected = any(
            item["kind"] == "pr-approve" and item.get("resolution") == "rejected" and item["fields"]["head_sha"] == pr.head_sha
            for item in items
        )
        if (patterns or _approve_every(pr, cfg)) and not rejected:
            if patterns:
                shown = ", ".join(patterns[:5]) + (f" and {len(patterns) - 5} more" if len(patterns) > 5 else "")
                summary = f"The PR is ready with green checks and changes code-owned paths ({shown}), so it merges only with the operator's approval of this head."
            elif cfg.approve_every_pr:
                summary = "The PR is ready with green checks. Until the factory's stages can read alert state and Loki, every PR merges only with the operator's approval of this head."
            else:
                summary = f"The PR is ready with green checks. Every PR in {pr.repo} merges only with the operator's approval of this head."
            item = {"kind": "pr-approve", **stage, "machine": "browser", "summary": summary}
            if pr.issues:
                item["ticket"] = _ticket(pr, cfg)[0]
            actions.append(act("pr-approve", "code-owned" if patterns else "every-pr", item=item))

    if block is None and merge is None:
        actions.append(act("merge", "passed-and-green", item={"kind": "merge", **stage}, urgent=urgent))
    return actions


def _outcome(check: dict[str, Any]) -> str | None:
    """The deploy outcome a digest PR's closed deploy-check carries to a chained merge: one a
    run closed as done with `healthy`, `unhealthy` or `stuck`. None for anything else: a check
    written closed (the board lets no record carry another), superseded, or still open."""
    result = check.get("result") if isinstance(check.get("result"), dict) else {}
    outcome = result.get("outcome")
    if check.get("open") or check.get("resolution") != "done" or result.get("carried_by") or outcome not in DEPLOY_OUTCOMES:
        return None
    return outcome


def _chain_decision(pr: PullRequest, why: str, built: tuple[ChainImage, ...], cfg: Config) -> Action:
    """The operator's `decision` on a chained merge (#3978), under its key: its build failed
    (`CHAIN_BUILD_FAILED`), or it built and no digest PR carried it within `digest_wait`
    (`CHAIN_NO_DIGEST`). Its deploy check keeps waiting for a digest PR either way: the
    answer is the operator's to carry out."""
    name = pr.repo.split("/")[-1]
    shown = ", ".join(image.name for image in built)
    sha = (pr.merge_sha or "")[:12]
    if why == CHAIN_BUILD_FAILED:
        summary = (
            f"{name}#{pr.number} is merged, and the build of its image ({shown}) on {sha} failed, so nothing of it is live. "
            "Its deploy check waits for a digest PR that carries the merge, and its issues are not woken before."
        )
        options = [
            "Re-run the build: once it succeeds, Renovate's digest PR carries the merge, and its deploy check closes this one's.",
            "Fix forward: a new PR fixes the build, and the digest PR for its image carries this merge too, as an earlier commit.",
        ]
    else:
        hours = int(cfg.chain.digest_wait.total_seconds() // 3600)
        summary = (
            f"{name}#{pr.number} is merged and its image ({shown}) built on {sha}, but no digest PR has carried it for "
            f"{hours} hours: Renovate has opened no digest PR for the image. Its deploy check waits for that digest PR."
        )
        options = [
            "Run Renovate: start it from its dependency dashboard, so it opens the digest PR, whose deploy check closes this one's.",
            "Push the image again: the build pushed none to the registry, so re-run it, and the digest PR that follows carries the merge.",
        ]
    item: dict[str, Any] = {"kind": "decision", "summary": _single_line(summary, 500), "options": options}
    if pr.issues:
        item["ticket"] = _ticket(pr, cfg)[0]
    key = f"{CHAIN_KEYS[why]}:{name}:{pr.number}"
    return Action("chain-decision", pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, item=item, item_key=key)


def _chained(
    pr: PullRequest,
    item: dict[str, Any],
    built: tuple[ChainImage, ...],
    carriers: Sequence[tuple[PullRequest, list[dict[str, Any]]]],
    build: str | None,
    cfg: Config,
    *,
    now: datetime | None,
    known_keys: frozenset[str],
    urgent: bool,
) -> list[Action] | None:
    """A chained merge's deploy check (#3978): it builds an image of the chain (`built`), which
    goes live only through the digest PR that pins it. `carriers`: the digest PRs that carry
    it (`chain.read`), each with its items on the board. `build`: its build, read while no
    digest PR carries it (`chain.build_of`).

    Carried by a merged digest PR (the earliest merged first): nothing while that PR's
    deploy-check is not written or open; once it closes with an outcome (`_outcome`), the
    merge's deploy-check is written closed with that outcome, `carried_by` naming that check,
    and the board's trigger wakes assess on its issues, urgently when unhealthy. One that
    closed without an outcome passes to the next merged carrier. Carried only by an open one,
    or by none whose check gave an outcome: nothing yet. Carried by none: by the build. Not
    read yet, or running: nothing. None `BUILD_GRACE` after the merge: in a satellite the check
    is written closed as `nothing-to-deploy`, and in a repo with deploy_paths (homelab's own
    `docker/<image>/`) the answer is None, so the merge's check is as it was before the chain.
    Failed: a `decision` (`CHAIN_BUILD_FAILED`), once. Built, and `digest_wait` after the merge:
    a `decision` (`CHAIN_NO_DIGEST`), once. Nothing else is written until a digest PR carries
    it: no deploy-check, so no wake before the image is live."""

    def act(kind: str, why: str, **more: Any) -> Action:
        return Action(kind, pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, **more)

    merged = sorted(
        (found for found in carriers if found[0].state == "merged" and found[0].merged_at is not None),
        key=lambda found: (found[0].merged_at, found[0].number),
    )
    for carrier, items in merged:
        checks = [found for found in items if found.get("kind") == "deploy-check"]
        if not checks or any(found.get("open") for found in checks):
            return []
        check = next((found for found in checks if _outcome(found) is not None), None)
        if check is not None:
            return [act("deploy-check", CARRIED, item=item, closed_as=_outcome(check), carried_by=str(check["id"]), urgent=urgent)]
    if carriers:
        return []
    assert pr.merged_at is not None
    since = None if now is None else now - pr.merged_at
    if build == NO_BUILD:
        if since is None or since < BUILD_GRACE:
            return []
        repo = next(repo for repo in cfg.repos if repo.name == pr.repo)
        if repo.deploy_paths:
            return None
        return [act("deploy-check", "nothing-to-deploy", item=item, closed_as="nothing-to-deploy", urgent=urgent)]
    why = (
        CHAIN_BUILD_FAILED if build == BUILD_FAILED
        else CHAIN_NO_DIGEST if build == BUILT and since is not None and since >= cfg.chain.digest_wait
        else None
    )
    if why is None:
        return []
    decision = _chain_decision(pr, why, built, cfg)
    return [] if decision.item_key in known_keys else [decision]


def _decide_done(
    pr: PullRequest,
    items: list[dict[str, Any]],
    cfg: Config,
    *,
    urgent: bool = False,
    waits: Sequence[dict[str, Any]] = (),
    carriers: Sequence[tuple[PullRequest, list[dict[str, Any]]]] = (),
    build: str | None = None,
    now: datetime | None = None,
    known_keys: frozenset[str] = frozenset(),
) -> list[Action]:
    """`urgent`: its deploy-check is written urgent (`_urgent`). `waits`: the open operator
    items on the PR (`_operator_waits`); its deploy-check waits on its open `session` item
    (#3738), by ID: that item's Done says the session rolled it out. A chained merge's
    (`chain.images`) is `_chained`'s, with its `carriers` and its `build`."""

    def act(kind: str, why: str, **more: Any) -> Action:
        return Action(kind, pr.repo, pr.number, (why,), subject="pr", head=pr.head_sha, **more)

    actions = []
    for item in items:
        if not item.get("open"):
            continue
        if item["kind"] in ("review", "work") and item.get("held_by") is None:
            actions.append(act("supersede", pr.state, item_id=item["id"]))
        elif (item["kind"] in PR_ITEM_KINDS and item.get("held_by") == RECONCILER) or (
            item["kind"] == "merge" and item.get("held_by") is None
        ):
            # The merge is the fact the item waited for; a close without one took it away.
            actions.append(act("done" if pr.state == "merged" else "supersede", pr.state, item_id=item["id"]))
        elif BLOCK_KEY.fullmatch(item.get("key") or "") and takes_back(item):
            # A block's decision (#3458) asks about an open PR only.
            actions.append(act("supersede", pr.state, item_id=item["id"]))
    # The decisions of homelab#4095 about an open PR go with its merge or close; the one
    # about its close goes with the merge only.
    gone = (CONTINUATION_LIMIT, FIXABLE_LIMIT, REVERTED_VERSION, UNVERIFIED_IMAGE, ORPHANED_LIMIT) + ((CLOSED_UNMERGED,) if pr.state == "merged" else ())
    for asked in _pr_decisions(items, *gone):
        actions.append(act("supersede", pr.state, item_id=asked["id"]))
    if pr.state == "closed":
        if pr.author in cfg.trusted_authors and not pr.from_fork:
            actions += _pr_decision(pr, CLOSED_UNMERGED, cfg, known_keys)
        return actions
    checked = any(item["kind"] == "deploy-check" for item in items)
    if carriers or checked:
        # A chained merge's decision (#3978) goes once a digest PR, open or merged, carries
        # the merge (homelab#4140): the wait it asked about is over. Once the merge's check
        # is written `chain.read` reads no link for it, so the check is then the carry.
        for asked in _chain_decisions(items):
            actions.append(act("supersede", CARRIED, item_id=asked["id"]))
    if pr.merge_sha is None or pr.merged_at is None or checked:
        return actions
    repo = next(repo for repo in cfg.repos if repo.name == pr.repo)
    item = {"kind": "deploy-check", "repo": pr.repo, "number": pr.number, "merge_sha": pr.merge_sha, "issues": _ticket(pr, cfg)[:10]}
    built = chain.images(pr, cfg)
    if built:
        found = _chained(pr, item, built, carriers, build, cfg, now=now, known_keys=known_keys, urgent=urgent)
        if found is not None:
            return actions + found
    if repo.deploys_through is not None:
        actions.append(act("deploy-check", "deploys-through-homelab", item=item, closed_as="deploys-through-homelab", urgent=urgent))
    elif pr.files_complete and not any(path.startswith(repo.deploy_paths) or repo.installs(path) for path in pr.files):
        actions.append(act("deploy-check", "nothing-to-deploy", item=item, closed_as="nothing-to-deploy", urgent=urgent))
    else:
        applies = _apply_items(pr, repo.hand_applied + repo.cluster_applied, cfg)
        # No field of the check says so (homelab#4818): its run and the release refusal go by the paths.
        bootstrap = _bootstrap_items(pr, repo, cfg)
        # Only the modules nothing at home shows are named: the run judges health alone for
        # those, and still looks for a cluster_applied module's change (#3857).
        hand = {module for _, module in repo.hand_applied}
        named = [apply["module"] for _, apply in applies if apply["module"] in hand]
        if named:
            item["hand_applied"] = named
        sessions = tuple(str(wait["id"]) for wait in waits if wait.get("kind") == SESSION and wait.get("id"))
        not_before = pr.merged_at + cfg.deploy_check_delay
        actions.append(
            act("deploy-check", "merged", item=item, not_before=not_before, after_items=applies + bootstrap, after_ids=sessions, urgent=urgent)
        )
    return actions


def decide(
    prs: list[PullRequest],
    pipeline_items: list[dict[str, Any]],
    owners: dict[str, str],
    cfg: Config,
    *,
    now: datetime | None = None,
    held: frozenset[str] = frozenset(),
    operator_items: list[dict[str, Any]] | None = None,
    rerunning: frozenset[str] = frozenset(),
    answered: dict[str, dict[str, Any]] | None = None,
    fixing: frozenset[tuple[str, int]] = frozenset(),
    rebased: Mapping[tuple[str, int], str] | None = None,
    links: chain.Links | None = None,
    incident: frozenset[tuple[str, int]] | None = None,
) -> list[Action]:
    """`now` runs the red-CI clock of dependency PRs (its assess item and the bot's rebase),
    the operator wait of a merged bump's deploy check (`OPERATOR_WAIT`) and a chained merge's
    clocks (`BUILD_GRACE`, `digest_wait`); without it they are off. `links`: what
    `chain.read` found for the chained merges that wait (#3978); without it each waits.
    `incident`: the PRs an incident's pause lets merge, the digest PRs that carry one among
    them, as (repo, number); None or empty without such a pause (homelab#4654).
    `rebased`: the base SHA each dependency PR was last asked to rebase at, by
    (repo, number) (`asked_rebases`, #3539). `held`: the repos where no
    dependency PR merges (`dependencies.holds`); their bumps are still reviewed (#4038).
    `operator_items`: the operator's open items
    (`list_operator_items`), where the board's own decision on a deploy check is when the
    pipeline's list leaves it out, and an urgent one makes a PR on its issue urgent.
    `rerunning`: the heads this pass runs again (`reruns`, #3416). `answered`: the decisions
    of escalate blocks this pass read (`decisions_to_read`, `read_decisions`), by ID (#3746).
    `fixing`: the open dependency PRs whose fix's issue is open (`dependencies.fixing`, #3458):
    no review and no block decision while it is."""
    by_pr = _by_pr(pipeline_items, [repo.name for repo in cfg.repos])
    waits = _operator_waits(pipeline_items, operator_items or [], repos=[repo.name for repo in cfg.repos])
    starts = _starts(prs, by_pr, cfg, fixing)
    free = _merge_lanes(prs, by_pr, cfg, held, waits, now)
    incident = incident or frozenset()
    incident_free = _merge_lanes(prs, by_pr, cfg, held, waits, now, incident) if incident else frozenset()
    known_keys = frozenset(item["key"] for item in pipeline_items if item.get("key"))
    urgent_issues = _urgent_issues(pipeline_items, operator_items or [])
    urgent_work = [item for item in pipeline_items if item.get("kind") == "work" and item.get("urgent") is True]
    links = links or chain.Links()
    read = {(pr.repo, pr.number): pr for pr in prs}
    actions = []
    for pr in sorted(prs, key=lambda p: (p.repo, p.number)):
        if pr.author in cfg.ignored_authors:
            continue
        items = by_pr.get((pr.repo, pr.number), [])
        urgent = _urgent(pr, urgent_issues, urgent_work, cfg)
        if pr.state == "open":
            start = (pr.repo, pr.number) in starts
            actions += _decide_open(
                pr, items, cfg, owners.get(pr.repo, ""), start=start, known_keys=known_keys, now=now, urgent=urgent, rerunning=rerunning,
                answered=answered, fixing=fixing, rebased=rebased,
            )
        else:
            carriers = [(read[found], by_pr.get(found, [])) for found in links.carriers.get((pr.repo, pr.number), ()) if found in read]
            actions += _decide_done(
                pr, items, cfg, urgent=urgent, waits=waits.get((pr.repo, pr.number), ()), carriers=carriers,
                build=links.builds.get((pr.repo, pr.number)), now=now, known_keys=known_keys,
            )
    # One bump's merge a repo, in its free merge lane (#4038).
    actions = _one_merge_a_repo(actions, read, cfg, free, incident, incident_free)
    merges = links.merges()
    actions = [_with_carries(action, merges) for action in actions]
    # The deploy-checks written closed go last, after every open one. The board wakes assess
    # when a closed one arrives and no open deploy-check names its issue yet, so an open one
    # written later in the same pass would come too late (#3001, 2026-11-25). The sort keeps
    # every other order, so a close still comes before the write that replaces it.
    return sorted(actions, key=lambda action: action.kind == "deploy-check" and action.closed_as is not None)


class Reviewers(Protocol):
    def request_review(self, repo: str, number: int, login: str) -> None: ...


def request_reviews(actions: list[Action], github: Reviewers, operator: str, *, write: bool) -> tuple[int, list[str]]:
    """Ask the operator on GitHub for a review of each PR that this pass writes a `pr-approve`
    item for: the item is on the board, and the request puts the PR in GitHub's own list and
    notifications. Returns how many were asked and the errors; one refused request does not
    stop the rest. A refused one is not asked again: the item is written, so the next pass
    decides no `pr-approve` for that head."""
    asked, errors = 0, []
    if not write:
        return asked, errors
    for action in actions:
        if action.kind != "pr-approve":
            continue
        try:
            github.request_review(action.repo, action.number, operator)
            asked += 1
        except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
            errors.append(f"{action.key}: review request: {str(exc)[:200]}")
    return asked, errors


class Rebaser(Protocol):
    def ask_rebase(self, repo: str, number: int, author: str) -> bool: ...


def asked_rebases(path: Path) -> dict[tuple[str, int], str]:
    """The base SHA each dependency PR was last asked to rebase at (#3539), from the tick's
    state file `REBASES_FILE`, `{"<repo>#<number>": "<base SHA>"}`. A file that is missing or
    can't be read is none: a PR may then be asked once more at the same base, which a ticked
    box answers by itself."""
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    asked: dict[tuple[str, int], str] = {}
    for key, sha in found.items() if isinstance(found, dict) else ():
        repo, _, number = str(key).rpartition("#")
        if repo and number.isdigit() and isinstance(sha, str):
            asked[(repo, int(number))] = sha
    return asked


def ask_rebases(
    actions: list[Action],
    github: Rebaser,
    path: Path,
    open_prs: Collection[tuple[str, int]],
    *,
    write: bool,
) -> tuple[int, list[str]]:
    """Ask the bot of each PR this pass decided a `bot-rebase` for to rebase it (#3539;
    Renovate alone, `_rebase`): `ask_rebase`, as the App. Returns how many were asked and the errors; one refused request
    does not stop the rest. Each one tried is kept in `path` at the base SHA it was decided
    at, refused or not, so a request GitHub refuses is not sent again every tick: the next
    move of the base asks again. Renovate's body with no box to tick is an error once, for
    the same reason. The file keeps only the PRs in `open_prs`. Nothing without `write`."""
    asking = [action for action in actions if action.kind == BOT_REBASE]
    if not write or not asking:
        return 0, []
    asked, errors = 0, []
    record = {key: sha for key, sha in asked_rebases(path).items() if key in open_prs}
    for action in asking:
        assert action.item is not None
        try:
            if github.ask_rebase(action.repo, action.number, action.item["author"]):
                asked += 1
            else:
                errors.append(f"{action.key}: rebase: the PR body has no rebase box to tick")
        except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
            errors.append(f"{action.key}: rebase: {str(exc)[:200]}")
        record[(action.repo, action.number)] = action.item["base_sha"]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({f"{repo}#{number}": sha for (repo, number), sha in sorted(record.items())}))
    except OSError as exc:
        errors.append(f"rebases: {REBASES_FILE} not written: {str(exc)[:120]}")
    return asked, errors


def reruns(prs: list[PullRequest], cfg: Config, asked: frozenset[str]) -> list[Action]:
    """A `rerun` action for each PR whose failed CI this pass runs again (#3416): open and
    ready, by a trusted author (not from a fork) or a dependency bot whose author is not
    ignored, without a conflict, its head read settled, with a failed check on a head not in
    `asked` (the heads earlier passes asked about, `asked_heads`). A draft is left alone: a
    work run's draft fails on purpose before its fix. A conflicting head will move."""
    actions = []
    for pr in sorted(prs, key=lambda p: (p.repo, p.number)):
        trusted = (pr.author in cfg.trusted_authors and not pr.from_fork) or _bot(pr, cfg)
        if (
            pr.state != "open"
            or pr.is_draft
            or pr.checks != "failed"
            or pr.conflicting
            or pr.head_unsettled
            or pr.author in cfg.ignored_authors
            or not trusted
            or pr.head_sha in asked
        ):
            continue
        actions.append(Action("rerun", pr.repo, pr.number, ("failed-check",), subject="pr", head=pr.head_sha))
    return actions


@dataclass(frozen=True)
class Rerun:
    """A workflow run whose failed jobs a pass ran again, or, `run_id` None, a head asked about
    with none to run: its failure is no workflow run's (a status), each failed run was re-run
    already, or, with `moved_to`, the PR has that head by now (homelab#4410)."""

    repo: str
    number: int
    head: str
    run_id: int | None
    workflow: str
    moved_to: str | None = None


class Rerunner(Protocol):
    def failed_runs(self, repo: str, sha: str) -> list[tuple[int, str]]: ...

    def pr_head(self, repo: str, number: int) -> str: ...

    def rerun_failed_jobs(self, repo: str, run_id: int) -> None: ...


def rerun(actions: list[Action], github: Rerunner, *, write: bool) -> tuple[list[Rerun], list[str]]:
    """Run the failed workflow runs of each `rerun` action's head again (`gh run rerun
    --failed`). Returns what was run again, by run, and the errors; a refused run does not stop
    the rest, and is not asked again: the head is recorded as asked (`record_asked`).

    The PR's head is read again just before each run: a push may have moved it since the pass
    read the PR, and a re-run on the old head joins the ref's concurrency group and cancels
    the new head's run (homelab#4410). Once it moved, or can't be read, nothing more is run
    again for that action."""
    done: list[Rerun] = []
    errors: list[str] = []
    if not write:
        return done, errors
    for action in actions:
        if action.kind != "rerun" or action.head is None:
            continue
        try:
            runs = github.failed_runs(action.repo, action.head)
        except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
            errors.append(f"{action.key}: failed runs: {str(exc)[:200]}")
            continue
        if not runs:
            done.append(Rerun(action.repo, action.number, action.head, None, ""))
        for run_id, workflow in runs:
            try:
                head = github.pr_head(action.repo, action.number)
            except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
                errors.append(f"{action.key}: head before the rerun of run {run_id}: {str(exc)[:200]}")
                break
            if head != action.head:
                done.append(Rerun(action.repo, action.number, action.head, None, "", moved_to=head))
                break
            try:
                github.rerun_failed_jobs(action.repo, run_id)
            except Exception as exc:  # noqa: BLE001 - GitHub's refusal is the message
                errors.append(f"{action.key}: rerun of run {run_id}: {str(exc)[:200]}")
                continue
            done.append(Rerun(action.repo, action.number, action.head, run_id, workflow))
    return done, errors


def asked_heads(path: Path) -> frozenset[str]:
    """The heads earlier passes asked to run again (`RERUNS_FILE`). A file that is missing or
    can't be read is none: GitHub's own count of a run's attempts still keeps a run to one
    re-run (`GitHub.failed_runs`)."""
    try:
        heads = json.loads(path.read_text())
    except (OSError, ValueError):
        return frozenset()
    return frozenset(head for head in heads if isinstance(head, str)) if isinstance(heads, list) else frozenset()


def record_asked(path: Path, asked: frozenset[str], actions: list[Action], prs: list[PullRequest]) -> None:
    """Write the heads asked about: this pass's `rerun` actions' and the earlier ones that are
    still an open PR's head, so the file stays as small as the open PRs. Raises OSError."""
    heads = {pr.head_sha for pr in prs if pr.state == "open"}
    kept = {head for head in asked if head in heads} | {action.head for action in actions if action.kind == "rerun" and action.head}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(kept)))


def hold_nudges(issues: list[Issue], pipeline_items: list[dict[str, Any]], cfg: Config, now: datetime) -> list[Action]:
    """One urgent `manual` item for each issue that has held a repo's bumps for `HOLD_NUDGE`
    (`dependencies.holding`, counted from the issue's creation, which wrote the hold), keyed
    `dependency-hold:<repo>:<issue>` so that it is written once: while the board lists an item
    under that key, open or closed, none is written again. It holds nothing, so the issue's
    fix stays the agents'. The operator holds it and closes it: the reconciler can't."""
    known = frozenset(item["key"] for item in pipeline_items if item.get("key"))
    actions = []
    for held, issue in dependencies.holding(issues, cfg.trusted_authors):
        if issue.created_at is None or now - issue.created_at < HOLD_NUDGE:
            continue
        name = held.split("/")[-1]
        key = f"dependency-hold:{name}:{issue.number}"
        if key in known:
            continue
        days = (now - issue.created_at).days
        item = {
            "kind": "manual",
            "ticket": {"repo": issue.repo, "number": issue.number},
            "summary": (
                f"Dependency bumps in {name} have been held for {days} days by {issue.repo.split('/')[-1]}#{issue.number}, "
                "the issue for an unhealthy bump. Close the issue once its fix is live, or lift the hold with the label "
                "hold-lifted; then mark this Done."
            ),
            "command": f"gh issue edit {issue.number} --repo {issue.repo} --add-label hold-lifted",
            "machine": "workstation",
        }
        actions.append(Action("hold-nudge", issue.repo, issue.number, ("dependency-hold",), item=item, item_key=key))
    return actions
