# How the factory works

The factory's design as it is now, for a reader new to it. The details live where they are
kept true, and this page links them:
- [`docs/README.md`](README.md): the tick, the factory user, the runner and Grafana in a run;
- [`factory/README.md`](../factory/README.md): the factory definition, file by file;
- each role's `AGENTS.md`: what a stage's run may do;
- [factory-board's README](https://github.com/sometimeskind/factory-board/blob/main/README.md):
  the board's items, kinds, verbs, claims, and the wakes it writes itself.

The design was worked out in homelab#3001's work doc, which only the operator can read. This
page carries what of it is still true (homelab#3899).

## Terms

| Term | Meaning |
|---|---|
| The factory | The whole system: the board, the orchestrator, the runner, the stages and the tool gateway (`sometimeskind/factory-gateway`, the board's `process:gateway` caller) |
| The board | The to-do service: an MCP server over Postgres (`sometimeskind/factory-board`). Its table of items is at once the operator's to-do list and the stages' job queue |
| Item | One row on the board: one thing someone has to do. Its assignee is `operator`, a stage or `merge`; its subject is an issue, a PR, an alert or a finding |
| The orchestrator | The deterministic part: the reconciler, the dispatcher and the merge script, run once a minute in the tick (`factory/orchestrator/`) |
| Reconciler | Reads GitHub and writes the items that follow from it. It keeps nothing between ticks: every tick reads again and writes only what is missing, so a lost, repeated or late tick changes nothing (`reconciler.py`) |
| Dispatcher | Claims the next claimable stage item for a free seat and starts its run (`dispatcher.py`). No run starts on a schedule, only because an item is claimable |
| Stage | `assess`, `work`, `review`, `deploy-check`, `plan`, `incident`, `approver`, `postmortem` or `health`: a queue of items, its seats, its time cap, its run's GitHub token and the role its runs start with (`factory/stages/<stage>/stage.toml`). `health` is switched on as a dry run (homelab#4782; [README.md](README.md#a-health-run)). The `retro` and `digest` stages are planned (homelab#3001 build step 7) and have no `stage.toml` |
| Role | What a stage's run is: `AGENTS.md`, `settings.json` and its scripts (`factory/roles/<stage>/`) |
| Seat | A place at a stage, a capital city's name and a type, `normal`, `urgent` or, at the approver stage alone, `approver`; it shows only on a claim |
| Claim | A run's hold on one item, until a time. It carries the run's token, which dies when the item closes |
| Run | One unattended session started for one item. Its ID is `<stage>-<UTC time>-<6 hex>`, used once ever, and every commit a `work` run makes carries the trailer `Factory-Run: <run id>` (`__main__.py`, `roles/work/git_work.py`) |
| The verdict | The commit status `pipeline/review` on a PR's head, written from a closed `review` item (`verdicts.py`) |
| Quiet period | The ten minutes (`quiet_period_minutes`) after the reconciler first saw an issue change before its `assess` item can be claimed. A later change merges into the open item, which keeps the earlier time, so a run of edits is assessed once |
| Bot PR | A PR by Renovate or Dependabot (a dependency PR) |

## The loop

```
assess ─→ work ─→ review ─→ merge ─→ deploy-check ─→ assess ─→ …
   ├─→ items for the operator ── the last one closed ──→ assess
   ├─→ a dated assess item ── the date reached ──→ assess
   └─→ close the issue, with evidence for each done-when item
```

**Assess** is the hub, the one stage on an issue. It reads the issue, its PRs and the live
system, and closes its item with one outcome: `work` (it writes the issue's `work` item, for
one PR or a few in one repo), `operator` (items for the operator: a decision, a manual step,
a session to plan large work), `wait` (the board writes the next `assess` item for the date),
`close` (with evidence per done-when item), `plan` or `none`. A failed done-when item after a
merge is the `work` outcome again: fixes go forward, with no special case. Every open issue
without the `parked` label is assessed. A closed issue gets no item, and an unclaimed `assess`
item on one is superseded unless it is urgent (`reconciler.py`, homelab#3750).

**What wakes assess.** The reconciler writes an `assess` item for a new issue, a changed one
and a reopened one, unless the operator holds it, and for a parent whose sub-issue closed
(README.md, "The factory's tick", has the rules). The board writes one itself when the operator's last holding item on the
issue closes, when the last open deploy check that names it closes, on a `wait`'s date, and
for a paging alert (factory-board's README, "What the board does by itself").

**Incident** works a page in assess's place when the board's `FACTORY_BOARD_ALERT_STAGE` says
so (homelab#4070). It finds the cause, sets the severity, folds in pages with the same cause
and closes `resolved`, `handed-off` (the operator's items) or `none`. A fix is an issue and
usually a `work` item on it, so it joins the loop above. A page never pauses the factory by
itself. The run does, by naming the factory merge that its diagnosis shows to be the cause
([decision](notes/a-run-pauses-the-factory-a-page-never-does.md)).

**Postmortem** looks back at an incident a run closed (homelab#4726). It audits each action from
the board's copy of the tool gateway's records and files an issue. One with follow-ups stays open,
so assess takes them into the loop; one without is closed at once (README.md, "A postmortem run").

**Approver** is outside the loop (homelab#4574). It answers another run's request at the tool
gateway while that run waits, from a seat of its own type (README.md, "An approver run").

**The staleness hash** (`input_hash`, `hashing.py`) covers the issue's title, body, open state,
the `parked` label, its sub-issues and the blob SHAs of its work docs on the default branch.
Items, PRs and comments are left out: each has its own trigger. The dispatcher stamps the hash
on an `assess` item when it claims it, a `work` item carries it, and a `work` item whose issue
changed since is closed as superseded at its claim. A running `work` run is not stopped when
its issue changes; only the next claim compares.

**Work, review, merge, deploy check** act on PRs. A PR's state has one home per fact:

| PR state | Where the fact lives |
|---|---|
| In work | A claimed `work` item, and the run's branch |
| Awaiting review | An open `review` item on the head |
| Review passed or blocked | The verdict on the head SHA, so a new push voids it |
| Waiting on the operator | An open `pr-approve`, `pr-merge` or `decision` item on the PR |
| Ready to merge | An open `merge` item, once per head |
| Merged, not live | Merged on GitHub; an open `deploy-check` item waits until the cluster runs it |
| Done | Read from the cluster by the deploy check, never stored |

There is no soak state: alerts watch all the time, assess checks the done-when, and a long
observation is a dated `assess` item, not a PR state.

## Rules that hold across the stages

- **A head is green** when every status and check run on it (the first 50) concluded success,
  neutral or skipped, `pipeline/review` left out. A head with no check at all reads `none`
  and gets no review and no merge item (`github.py`, `pull_requests.py`).
- **The merge reads no cluster state.** Its conditions are the PR's own facts; the deploy
  check and the self-stop's match cover the cluster (`merge.py`). It merges with the tick's
  own App token, not a narrowed one, pinned to the item's head (`--match-head-commit`).
  Nothing updates a branch after its review: a PR behind its base merges as it is when GitHub
  reports no conflict and its head is green. Two PRs that pass alone and break together are
  caught by the deploy check and assess, and fixed forward.
- **Nothing reverts mechanically.** An unhealthy change gets an urgent `assess` item, and the
  factory's own PR carries the revert or the fix (`roles/assess/AGENTS.md`).
- **Why the verdict is required.** A `work` run's token has `contents: write`, which is all
  GitHub needs to merge; without the required check a run could merge its own PR outside the
  code-owned paths.
- **Bot PRs run in two lanes** (#4038). Review has no lane: every bump that may start gets its
  `review` item at once, whatever the repo's other bumps are doing and in a held repo too,
  and waits in the board's queue with every other review; its `pr-approve` item or block
  `decision` is written as soon as its review closed. Merge is one at a time a repo: a
  `merge` item is written for the oldest bump ready to merge, only while no other bump of
  the repo has an open `merge` or `pr-merge` item or is merged with its deploy check open,
  and never in a held repo, so a deploy check blames the right bump
  (`pull_requests._merge_lanes`). A bump whose fix is in flight gets no `review` item, block
  decision or `merge` item, unless the operator approved its head; an open dated `assess`
  item is no fix in flight (`pull_requests._fixing`, homelab#4889).
- **A bot PR closed unmerged** gets no item, and its open `pr-approve`, `pr-merge` or block
  decision is superseded: closing the PR is how the operator declines a version
  (`pull_requests.py`).
- **A satellite merge's deploy check** waits for the Renovate digest PR that carries its
  image, and takes that PR's outcome ("The satellite chain", below). Only a satellite whose
  merge builds no image of the chain (agent-matrix, installed through homelab's `ucore/`)
  has its check written closed as `deploys-through-homelab` at the merge. factory-board is
  in the chain since homelab#3864: its image goes live through Renovate's digest PR of its
  own, so a board change needs no hand bump in homelab.
- **The reconciler writes every decision it takes as a keyed item** (homelab#4095). A trusted
  author's PR closed unmerged (`closed-unmerged:<repo>:<pr>`), the continuation and fixable
  limits (`continuation-limit:<repo>:<pr>`, `fixable-limit:<repo>:<pr>`), a bump that puts
  back a reverted version (`reverted-version:<repo>:<pr>:<revert>`) and the orphaned sweep's
  limits (`orphaned-limit:<repo>:<issue>`, `orphaned-pr-limit:<repo>:<pr>:<head>`) are `decision` items for the operator, once a key,
  with the PR's first referenced issue (or the issue) as their ticket, beside the block
  decision on a bot PR, the chain's decisions, the tripwire's, `pr-approve`, `pr-merge`,
  `terraform-apply`, the `manual` item to run pilot's bootstrap again (`bootstrap:<repo>:<pr>`,
  homelab#4818) and the ticket cap. The reconciler reads no answer: the item's close wakes
  assess on its ticket. A key that aged out of `item_lookback` while its fact holds is
  written again. A stranger's or a fork's issue or PR gets no item and no run, a decision
  included (homelab#3940).
- **The reconciler takes back its own decisions** (homelab#4432). The board gives each of
  them to the operator. Once the fact one asked about goes away, the next pass supersedes it,
  with one of the causes below. It is never closed as done, on the operator's approval of a
  blocked head either: the reconciler answers nothing for them. Only an open decision the
  reconciler wrote and a person holds is taken back (`reconciler.takes_back`): one a run
  holds or someone else wrote is left alone, and one the operator answered first keeps its
  answer. The board accepts these pairs of key and cause and refuses any other
  (`SUPERSEDE_CAUSES` in factory-board's `kinds.py`), so a new one goes there first:

  | Key | Superseded when | Cause |
  |---|---|---|
  | `dependency-block:<repo>:<pr>:<head>` | The PR's head moved, the operator approved the head, the PR merged or closed | `head-moved`, `approved`, `merged`, `closed` |
  | `continuation-limit:<repo>:<pr>`, `fixable-limit:<repo>:<pr>` | The PR merged or closed | `merged`, `closed` |
  | `closed-unmerged:<repo>:<pr>` | The PR was reopened, or merged | `reopened`, `merged` |
  | `reverted-version:<repo>:<pr>:<revert>` | The operator approved the PR's head, the PR merged or closed | `approved`, `merged`, `closed` |
  | `unverified-image:<repo>:<pr>:<head>` | The head moved, the operator approved it, the digest verified, the PR merged or closed | `head-moved`, `approved`, `verified`, `merged`, `closed` |
  | `chain-build:<repo>:<pr>`, `chain-digest:<repo>:<pr>` | A digest PR carries the merge, or the merge's deploy check is written | `carried` |
  | `orphaned-limit:<repo>:<issue>` | The issue closed, or an assess run closed on it after the decision was written | `closed`, `assessed` |
  | `orphaned-pr-limit:<repo>:<pr>:<head>` | The head moved, the PR merged or closed | `head-moved`, `merged`, `closed` |

- **The reconciler writes the day's items** (homelab#3975), since the board has no clock
  (`reconciler.decide_daily`). A `health` item, keyed `health:<YYYY-MM-DD>` by the UTC date,
  from `health_at_utc` (05:30) on; a `digest` item, keyed `digest:<YYYY-MM-DD>`, once that
  day's `health` item is closed, or from `digest_at_utc` (07:00) on when it is still open or
  was never written, so a failed health run still gets a digest. Each is written once a day: a
  key the board lists, open or closed, is not written again. A day with no pass after the hour
  is skipped, never caught up. For the same reason an older day's `health` item that is still
  open is closed as superseded, with the cause `past-day`, unless a run holds it
  (homelab#4674), and the dispatcher starts no run on one (`past-day` among its skips). A run
  starts for the `health` item since homelab#4782, as a dry run. None starts for the `digest`
  item yet: the stage has no `stage.toml`, so the dispatcher passes its items over (`no-stage`)
  and they stay open.
- **No run starts a subagent** or writes into another session: every role's settings deny
  `Agent`, `Task`, `ListAgents`, `SendMessage` and `herdr`.
- **A run's GitHub token lasts an hour** and isn't renewed, while a `work` run may take 180
  minutes (`tokens.py`; homelab#3482).
- **After two `assess` claims in a row**, an ordinary `assess` item gives way to the oldest
  ordinary `work` item if one waits (`dispatcher.py`).
- **An urgent item never stops a running run.** It takes its stage's urgent seat, and every
  gate but the usage shares holds it as it holds any other item.
- **The reconciler runs through a pause and an infra window.** Only the dispatcher's starts
  and the merge script stop. An incident's pause lets the incident's own work start and merge
  (homelab#4654; [README.md](README.md), the Pause row).
- **When the board can't take a run's result**, the runner tries again each tick until the
  claim runs out, which then counts as an expiry (`runner.py`).
- **Every tick line and run record carry the program's short SHA** (`sha=`, from
  `FACTORY_SHA`, which the tick wrapper sets).

## The satellite chain

A merge in a satellite deploys nothing by itself: its workflow builds an image and pushes it
to ghcr.io, and the image goes live when Renovate's digest PR in homelab, which pins the new
digest, merges and syncs. So the satellite's deploy check is the digest PR's, and the issues
the satellite PR references are woken only once that check has closed (homelab#3477,
homelab#3978).

- **What is chained.** `[chain]` in `factory/factory.toml` lists each image of ours the
  cluster pins (`[[chain.images]]`: its repo and the workflow that builds it) or leaves it
  `outside`. A merge is chained when it builds one (`chain.images`): every merge of a
  satellite in the table, and a homelab PR under an image's `path` there, which is chained as a
  whole, its manifests' change included. No image has a `path` since homelab's own moved to
  homelab-images (homelab#3152). A merge that builds only an image outside the chain keeps the
  deploy check it had before. So does one that builds an image of `[[chain.attest_only]]`, which
  no homelab manifest pins. homelab doesn't pin the working rooms' at all (homelab#4864): no
  digest PR of homelab's would ever carry such a merge, so chained it would ask the operator for a
  decision every time. It pins `homelab-ci`, its CI's job image, in its workflows alone
  (homelab#4835): that digest PR deploys nothing, so its check has no outcome to carry. Those
  images are listed for the attestation a digest PR that pins one needs.
- **The link** (`chain.read`, in the tick). A digest PR is a dependency bot's PR in homelab,
  open or merged. Its pins are the `ghcr.io/sometimeskind/<image>@sha256:` the lines of its
  diff add (`chain.pins`), and each pinned image's config carries the commit its build ran on
  (the `org.opencontainers.image.revision` label, read from ghcr with its anonymous pull
  token, `chain.revision`). The digest PR carries a merge when that commit is the merge or a
  later one of the image's repo (`GitHub.includes`), so one digest PR may carry several
  merges. Nothing is read while no chained merge waits, and what can't change (a head's pins,
  a digest's revision, an inclusion, a build that succeeded) is kept in `chain.json` beside
  the tick's other state.
- **What a digest PR carries, on the board** (homelab#4654). The digest PR's `review` and
  `deploy-check` items name the merges it carries in `carries`, as the pass that first writes
  the item reads them (at most 50; `pull_requests._with_carries`). The board lets those items
  through an incident's pause when one of the names is the fix's. It never adds a name to an
  item it has, so a link the pass got no answer for stays out of the item. A digest-only PR
  gets no review, so before it merges only the tick's own link says what it carries. The digest
  PR's deploy-check run has a clone of each repo the item names, to read (homelab#4787;
  `tokens.repos_for`): the change it puts live is there, and homelab's diff has a digest alone.
- **The wait.** A chained merge gets no deploy check at its merge, so nothing wakes assess on
  its issues then, and the orphaned sweep leaves those issues alone while it waits. Once the
  first merged digest PR that carries it has its own deploy check closed by a run with
  `healthy`, `unhealthy` or `stuck`, the reconciler writes the merge's deploy check closed
  with that outcome and `carried_by` naming that check (factory-board#55). The board's
  trigger then wakes assess on the issues it references, urgently when unhealthy, as for any
  closed deploy check.
- **Was an image built.** While no digest PR carries the merge, its build is read
  (`GitHub.build`, the workflow's push runs on the merge commit). None ran, fifteen minutes
  after the merge (`BUILD_GRACE`): the check is written closed as `nothing-to-deploy` for a
  satellite (a merge in homelab-images that changes no image is one), and as before the chain
  for a homelab PR. The build failed: a `decision` for the operator, keyed `chain-build:<repo>:<pr>`. It built and no open or merged digest PR carries
  the merge `digest_wait_hours` (3) after it: a `decision`, keyed `chain-digest:<repo>:<pr>`
  (Renovate opened no digest PR for the image). Each is written once, and the check still waits for
  a digest PR: a later build carries an earlier merge too. Once an open or merged digest PR
  carries the merge, or the merge's check is written, the reconciler supersedes the decision
  (`carried`), so it no longer waits on the operator and its close wakes assess on its ticket
  (homelab#4140).
- **Dependency bumps.** A merged bump in a satellite stays in flight until its carried check
  closes, so it holds its repo's next merge as before. A homelab bump that changes a chained
  image's `docker/<image>/` does not hold homelab's merges while it waits: the digest PR that
  carries it is a homelab bump too, and its check judges both.
- **What is left.** A merge is read only while it is in the read's window of 48 hours
  (`closed_lookback_hours`): one no digest PR carried by then gets no deploy check, and its
  issues are left to the orphaned sweep.
