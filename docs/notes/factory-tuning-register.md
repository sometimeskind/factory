---
description: "The factory's starting values, each with the signal that says whether to change it: where the value is set, what is measured, the reading that argues for loosening it and the one for tightening it, and whether a record gives that signal today; read it before changing a value in factory/, and add a row with every new value"
type: reference
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-12T08:34:24Z }
verified:
  - { by: claude-code/claude-fable-5-2, at: 2026-11-29T00:00:00Z }
---

# The factory's tuning register

Every value below was agreed as a value to start with (#3001). A value is changed by a PR
that names the signal and the reading that moved it; "it feels off" is a reason to look at
the signal, not to change the value. A new value gets a row in the PR that adds it. The
weekly report that prints these signals is not built yet (#3259): until it is, each is read
by hand from the records named here. `wanted` has a report of its own already (#3326, below).

## The records

| Record | Where | Holds |
|---|---|---|
| Run line | `event=run` in `journalctl --user -u factory-tick` on pilot | One a run: `stage`, `outcome` (`closed`, `released:<reason>`, `cap`, `stopped`, `no-result`, `invalid`, `refused`, `hollow`, `usage-limit`, …), `harness`, `cost_usd`, `tool_calls` and `tool_errors` (the answered calls of every tool, and those that failed; `-` when they could not be counted), `dead_tools` (on a hollow run), `w5_start`, `w5_end`, `w7_start`, `w7_end`, `wanted` (`<capability>:<effect>,…`, when the result named any), and `friction` (`<kind>:<cost>,…`, when the result named any; its `where` and `why` stay on the board, homelab#3907) |
| Dispatch line | `event=dispatch`, same journal | One a tick: what was started, or the `gate` that stopped it (`memory`, `start-limit`, `deploy-check-start-limit`, `usage-share`, `paused`, …) |
| Probe line | `event=usage-probe`, same journal | The `pool` (homelab#4814), its two windows in points, and the probe's cost |
| Item result | The board, an item's `result` (`list_pipeline_items`, `my_issue_items`) | A stage's close: review's verdict and four checks, assess's outcome, rubric and done-when rows, a deploy check's outcome, a work run's outcome |
| Operator's close | The board, an operator item's resolution | Done, the answered option, a reply, a rejection with its reason |
| Gauges | Prometheus, `factory_board_*` | Open and claimable items by kind, their age, claims, issues at the fix-forward limit, the pause |

The three kinds of line live in pilot's journal only, which keeps what its size limit allows
and is gone with the box: a report over weeks needs them kept somewhere durable first
(#3259).

## Pacing and capacity

| Value | Set in | Signal | Loosen when | Tighten when | Signal today |
|---|---|---|---|---|---|
| `five_hour_share` 0.85, the combined ceiling (0.50 until #3753) | `factory/factory.toml` | Share of ticks with `gate=usage-share` while an item was claimable; the operator's own sessions meeting a limit | The gate holds starts most of a day and `w5` at the window's reset is well under 100 | The operator hits the 5-hour limit in a week the factory ran | Dispatch and probe lines; the operator's limit hits are not recorded |
| `own_five_hour_share` 0.50, `own_seven_day_share` 0.75 (#3753; the weekly one 0.50 until homelab#4124, which `gate=own-share` held on 340 ticks of the week to 2026-12-19) | same | Share of ticks with `gate=own-share` while an item was claimable; `own_w5` and `own_w7` on run lines against `w5` and `w7` | The gate holds starts most of a window while the account's `w5` is low (the overcount from sessions beside a run is large) | The operator's sessions meet the combined ceiling in windows the factory used its share of | Dispatch and run lines |
| `urgent_five_hour_share` 0.85 | same | `passed=usage-share` on start lines, against the urgent items it let through and the window's reset | Not 1.0: the reconciler and the board write urgent items with nobody's say (an alert's, an unhealthy deploy check's), so a flapping alert must not spend the operator's part of the window (#3453, 2026-12-03: the fix for outbound mail, #3452, waited over three hours for the window at 51%) | Urgent runs regularly meet the ceiling, or the operator hits the 5-hour limit in a window with urgent starts | Dispatch lines |
| `seven_day_share` 0.85 | same | `w7` on the day before the weekly reset | It closes the gate with days of the week left and little operator use | The operator hits the weekly limit | Probe lines |
| `five_hour_share` and `seven_day_share` 0.85 of each `agy` pool (homelab#4814; no stage lists one yet) | `[dispatcher.pools]`, same file | `pool` on the start lines of reviews, against the pool's probe lines and `event=pool-backoff` | Reviews go to `claude` while the pool's windows reset well under 100 | Runs in the pool end `usage-limit`, or the operator meets a limit in `agy` | Dispatch, probe and run lines |
| `starts_per_hour` 12, every stage but deploy-check | same | Ticks with `gate=start-limit` | It ever stops a start that was wanted | A loop of failing starts reaches it | Dispatch lines |
| `deploy_check_starts_per_hour` 12 | same | Ticks with `gate=deploy-check-start-limit`; deploy checks released `not-live` and started again | It holds deploy checks of merges that were live (#3414: counted with the others, a burst of them closed the shared gate for about 45 minutes on 2026-12-02) | One deploy check retried in a loop uses most of it | Dispatch and run lines |
| `memory_floor_mb` 1536 | same | Ticks with `gate=memory`; an OOM kill of a run or a session | It blocks starts for hours with no kill seen | A run or an interactive session is killed | Dispatch lines; kills only in the journal |
| `pilot_seats` 1 normal, 1 urgent, 1 approver (homelab#4574: a run of at most ten minutes, while the run that asked waits) | same | Age of the oldest claimable item (`factory_board_oldest_claimable_item_timestamp_seconds`) against runs' durations | Items wait for a seat longer than a run takes, with memory and usage to spare | Two runs at once starve each other or the operator | Gauge and run lines |
| `usage_backoff_minutes` 60 | same | Runs ending `usage-limit` twice in a row | The window reset well before the hour | A second run ends `usage-limit` right after the wait | Run lines |
| A model's back-off: until the limit's `resetsAt`, at most 8 days; 6 hours when the stream gives none | `MODEL_BACKOFF`, `MODEL_BACKOFF_MAX` in `factory/orchestrator/runner.py` | The first run on the role's model after a back-off | The 6 hours were used (no `resetsAt`) and that run succeeded: the model was free sooner | That run ends `usage-limit` again | `event=model-backoff`, and `model` on run lines |
| A merged bump's deploy check waiting on the operator holds its repo's next merge for 6 hours | `OPERATOR_WAIT` in `factory/orchestrator/pull_requests.py` (#3413, the operator's answer of 2026-12-02; since #4038 it holds merges only, reviews have no lane) | Bumps that merge past a waiting check, and how their deploy checks close (`alongside` names the waiting one) | The operator answers such items late most days and the bumps behind them close `healthy` | A bump merged past a wait closes `unhealthy` and the fault can't be told apart from the waiting one's | `event=action kind=merge` lines on a bump while an earlier one's check is open; deploy-check results |
| `quiet_period_minutes` 10, `deploy_check_delay_minutes` 10 | same | Assess runs that close `none` because the issue changed again; deploy checks released `not-live` | Nothing was ever edited inside the period | Runs start on text that is still being written; most deploy checks release once | Item results, run lines |
| `health_at_utc` 05:30, `digest_at_utc` 07:00 (homelab#3975; #3959's design) | `[reconciler]` in `factory/factory.toml` | Whether the day's `health` item is closed before the digest's hour, and when the digest is read | Later: the `health` item is still open at the digest's hour most days | Earlier: `health` closes long before its digest is wanted | `event=action kind=digest` lines: `why=health-closed` against `why=due`. Every one says `due` before homelab#4782 switched the `health` stage on, since no run closed a `health` item until then |

## Time caps

| Value | Set in | Signal | Loosen when | Tighten when | Signal today |
|---|---|---|---|---|---|
| `cap_minutes`: assess 40, review 40, deploy-check 30, work 180 | `factory/stages/<stage>/stage.toml` | Share of the stage's runs with `outcome=cap`; the spread of durations | More than one run in twenty ends at the cap and its transcript shows it was still making progress | The longest ordinary run takes under half the cap for a month (a stuck run then holds its seat for nothing) | `outcome=cap` and `minutes` on the run line |

## Limits that end in a decision item

Each of these stops the factory from trying again and asks the operator. The signal is the
same for all: how often the limit is reached, and what the operator then chose.

| Value | Set in | Loosen when | Tighten when | Signal today |
|---|---|---|---|---|
| Fix-forward limit: 3 `work` items an issue since the operator acted (also the cap on pull requests a ticket) | The board, `fix_forward` | The operator's answer at the limit is "go on" most times | The third attempt almost never succeeds where two failed | `factory_board_issues_at_fix_forward_limit`; the answers are on the items |
| `continuation_limit` 3 a PR | `factory/factory.toml` | As above | As above | Item results |
| `orphan_limit` 2 | same | The sweep's third assessment would have found work | The sweep's assessments all close `none` | Assess results with reason `orphaned` |
| Self-stop's match: a page in a namespace within 2 hours after a factory merge there, or after the Done of a talos or helm apply (homelab#4571), gets that PR as a lead on its item, and pauses nothing (#3475, #3697) | `WINDOW` in `factory/orchestrator/selfstop.py` | Runs working a page keep finding the lead's merge was not at fault, the page coming late in the window | A merge that caused a page only paged after the two hours | The `leads` on alert-born `assess` items (`list_pipeline_items`) and what the runs on them concluded |
| Two failed runs in a row on an item (a claim that expired, or one released as `result-refused` or `usage-limit-repeat`) | The board | The second expiry was pilot's fault (a reboot, a window) | A third try never helps | The decision items written for it |
| `work`: 30 points of the 5-hour window a ticket (the operator, 2026-11-29: in usage, not dollars; about $15 of Fable through `claude -p`), 2 `fixable` rounds a PR. Set in `-p` points: since #3242 `work` runs on `claude --bg`, which used about half the points for the same tokens in the spike, so look at it again after the trial | `ticket_points` and `fixable_rounds` in `factory/factory.toml`: at the cap the reconciler writes one `decision` item on the issue and holds the ticket's `work` items (`event=ticket does=capped cap_by=points`); at the rounds the PR side writes one `decision` item on the PR's issue (key `fixable-limit:<repo>:<pr>`) and logs `event=action kind=pr-decision why=fixable-limit` (homelab#4095) | Tickets that end well routinely pass it; the operator's answer at the cap is "go on" | Tickets past half of it rarely end `ready` | `ticket_points`, `ticket_cost_usd` and `ticket_runs` on each run line, and the totals on `event=ticket does=removed`. The points include whatever else used the window during the run, so read them beside the dollars |
| Assess's `wait`: at most 90 days ahead | The board, `MAX_WAIT_DAYS` | A run asks for longer and says so | Dated items come back with nothing to check | Assess results |

## Who does the work

| Value | Set in | Signal | Change when | Signal today |
|---|---|---|---|---|
| Model and effort (Opus and Sonnet are 5.6 since homelab#4240 on 2026-12-22, and 5.5 in every figure here, at the same token prices; deploy-check names its effort since then, because the API's default is `high` on Sonnet 5.5 and `medium` on 5.6): assess Sonnet 5.6 high with Opus 5.6 as `fallback_model`, a trial since #3842 (from 2026-12-10 18:00 to 2026-12-11 07:35 UTC an assess run on Opus used about 1.07 points of the 5-hour window and $0.55, a deploy check on Sonnet about 0.46 points and $0.13; the weekly window was then on course to hold every start five days before its reset). Before it, assess Opus 5.5 high with Fable 5.2 as `fallback_model` (#3454: the six assess runs of the 5-hour window from 2026-12-03 05:20 UTC, all on Fable and none a dated re-check, used 21 of its 51 points, and from 2026-11-29 to 12-02 an assess run on Fable used about 3.8 points against 0.6 on Opus; this replaced #3417's Opus for dated re-checks alone); review Opus 5.6 high with Fable 5.2 as `fallback_model` (#3701: in the 5-hour window of 2026-12-09 09:30 UTC six Fable reviews used 36 of the factory's 53 points, 5 to 9 each, against 1 to 2 for a review on Opus; from #3235 until then review ran Fable with Opus as the fallback, and from homelab#3266 on 2026-11-29 until #3235 on Opus alone), except a review of a Renovate or Dependabot PR, which starts on Sonnet 5.6 (`dependency_model`, #3411: on Fable those reviews were 32 of the factory's 48 points in the 5-hour window of 2026-12-02 09:20 UTC, one costing about 2 points for a one-line patch bump; past Sonnet's limit it now goes to the stage's one fallback, Fable). The small-PR split (`small_model` Opus at 100 lines, #3429) went with #3701, since every review now starts on Opus. Whether depth on large PRs suffers is read from #3410's comparison: the Opus shadow arm, a second independent Opus review, and Neon; deploy-check Sonnet 5.6 high, work Opus 5.6 high | `factory/roles/<role>/settings.json`, `fallback_model`, `dependency_model`, `small_model` and `small_lines` in `factory/stages/<stage>/stage.toml` | Cost a closed item by stage, beside that stage's quality signal below. The Opus days give a first comparison of the two models on the same stages | A cheaper model holds the quality signal for two weeks, or the quality signal is bad and the errors are ones a stronger model would not make | Cost: run lines. Quality: below |
| Each role's tools (no MCP server but the Grafana gate and the tool gateway, where a run may ask for the web and every web row is `never` as of 2026-12-26, homelab#4576; no subagents; work runs no code) | same | `wanted` by stage and capability, `blocked` against `slower` | A capability is `blocked` in more than a few runs of a stage, and granting it opens no path the role's threat model closes | `python -m factory.orchestrator wanted` on pilot (#3326): a week of run lines by stage and `capability:effect`, with the run IDs and each run's `why` from the board; `pattern=yes` on a capability three runs or more asked for, which the retro stage answers ([the tick](../README.md#the-factorys-tick)) |
| deploy-check's lean flags: `tools` (Bash, Read, Write, Edit) and `static_system_prompt`, a trial (homelab#3890, step 1) | `factory/stages/deploy-check/stage.toml` | Turn-1 tokens, turns and session totals of the first 10 lean runs or more, against the 145 runs on Sonnet 5.6 and Claude Code 2.1.354 before them (2026-12-22 09:40 to 2026-12-24 10:42 UTC; medians: 24,741 turn-1 input tokens, 11 turns); and how they closed | Take them to assess and review: the tokens fall, and no more runs fail or are released than before. Take them out: a run fails or guesses for want of a tool, or closes get worse | homelab's `scripts/factory-turn-usage.py`, run by the operator; run lines and item results |
| `work`'s gate: at most 3 pull requests, no work doc, one repository | `factory/roles/assess/AGENTS.md` | Share of `work` items that end `gave-up` or `fork`; share of `plan` outcomes whose session then did it in three pull requests or fewer | Loosen: `plan` items turn out small. Tighten: gave-up and fork are common on 2- and 3-PR tickets | Work and assess results |
| Trusted authors, the strict path list | `factory/factory.toml`, `.github/CODEOWNERS` | Not tuned by a signal: a security boundary, changed by decision | | |

### What the move from 5.5 to 5.6 did to usage

Finished runs in the 48 hours before and the 48 hours after the merge of factory#52
(2026-12-22 09:20 UTC, homelab#4240), from their run records. Each cell is before → after;
points, dollars and minutes are means a run. The after window ends before deploy-check's
lean flags came (factory#84).

| Stage | Line | Runs | Points of the 5-hour window | Cost (USD) | Minutes |
|---|---|---|---|---|---|
| work | Opus | 30 → 37 | 1.52 → 1.59 | 3.00 → 2.08 | 13.7 → 12.0 |
| review | Opus | 28 → 153 | 0.75 → 0.72 | 0.71 → 0.93 | 2.3 → 2.6 |
| review of a dependency bump | Sonnet | 12 → 28 | 0.33 → 0.37 | 0.21 → 0.34 | 1.4 → 2.1 |
| assess | Sonnet | 98 → 160 | 0.38 → 0.52 | 0.26 → 0.52 | 2.0 → 2.8 |
| deploy-check | Sonnet | 51 → 133 | 0.20 → 0.48 | 0.14 → 0.41 | 1.1 → 2.3 |
| plan | Opus | 3 → 5 | 1.67 → 0.60 | 1.23 → 1.32 | 3.7 → 3.4 |

- **Opus:** a work or review run used about the same points as before. Work cost about 30%
  less a run, review about 30% more. Plan has too few runs to read.
- **Sonnet:** a run used more. An assess run took about 1.4 times the points and twice the
  dollars, a deploy check about 2.4 times the points and 2.9 times the dollars. Dependency
  reviews cost about 1.6 times as much, on few runs.
- **The model is not shown to be the cause.** Claude Code was updated to 2.1.354 on the same
  day, and the two windows worked different items.
- **Trust the dollars before the points.** Points are whole numbers read at a run's start and
  end and include whatever else used the window meanwhile: deploy checks on Sonnet 5.5 used
  about 0.46 points a run on 2026-12-10 (the first row above), as many as on 5.6 here, at
  $0.13. Runs that crossed a reset of the window are not in the points means.
- This is usage only. Whether the results got better or worse was not compared, and no value
  was changed on this reading.

## Whether a stage judges well

The hardest to see, and no count of runs shows it. The ground truth is what happened
afterwards, and each row is a join of two records that nothing makes today (#3259).

| Stage | Wrong in this way | Seen as |
|---|---|---|
| Review | Passed a change that was wrong | A `pass`, then an `unhealthy` deploy check on that PR, a revert of its merge, or a fix-forward `work` item on the same issue |
| Review | Blocked a change that was fine | A `block`, then the operator approved that same head, or answered the `escalate` decision with "as built" |
| Review | Asked for the wrong fix | A `fixable` block whose continuation run changed nothing the next review accepted (the same check fails again) |
| Assess | Sent the wrong issue to work | A `work` outcome, then `gave-up` or `fork` on the first run |
| Assess | Asked what it could have found out | A `decision` or `session` item the operator rejected, or answered with a reply that points at the repo |
| Assess | Closed too early | A `close`, then the issue reopened or a new issue naming it |
| Deploy check | Said healthy when it was not | `healthy`, then a paging alert in that namespace within the day |
| Work | Handed over what was not ready | `ready`, then a review block; the rounds a PR took to merge |

A share is worth acting on only with enough runs behind it: under twenty results of a
stage, read the cases and not the percentage.
