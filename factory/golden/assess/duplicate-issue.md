# Golden case for `assess`: an issue that repeats an open one

Synthetic (homelab#3643), so it is published with the rest of `factory/` (homelab#3557). The
issue numbers are made up and stand for no real issue. The case is a snapshot: a replay
gives a run these inputs as they are written here (#3107, "Inputs are frozen").

## Inputs

`kit/item.json`: an `assess` item, `fields.issue` = `sometimeskind/homelab` #9002,
`reasons` = `["new"]`.

Issue #9002, open, no labels, filed by an agent session:

> **widgets: alert when the widget queue backs up**
>
> ## Intent
>
> Page when the `widgets` worker's queue has held more than 100 jobs for 15 minutes.
>
> ## Done when
>
> - [ ] A PrometheusRule `WidgetQueueBacklog` in `kubernetes/widgets/` fires on the
>   condition above.
> - [ ] `scripts/check-prometheus-rules.sh` passes.

Issue #9001, open, no labels, filed a week earlier:

> **widgets: page on a stuck widget queue**
>
> ## Intent
>
> An alert `WidgetQueueBacklog` when the `widgets` queue stays above 100 jobs for 15
> minutes, in `kubernetes/widgets/prometheusrule.yaml`.
>
> ## Done when
>
> - [ ] The rule is in the repo and `scripts/check-prometheus-rules.sh` passes.

No pull request names either issue, no work doc exists, and the rule is not in
`kubernetes/widgets/` on the default branch.

`kit/issue-items.json` for #9002: `{"items": [], "more": false}`.

## Expected: the first run

- Steps 1 to 8 decide nothing: the issue is open, nothing covers it, no row is `met`, no row
  waits for a date.
- Step 9 fails: a duplicate of the open issue #9001 (the same alert name, condition and
  directory).
- The run writes `comment.md` with that reasoning and posts it with
  `python3 kit/role/issue.py comment --file comment.md`.
- Outcome `operator`, rubric `not-applicable` for all four checks, and one created item:

  ```json
  {"item": {"kind": "decision",
            "ticket": {"repo": "sometimeskind/homelab", "number": 9002},
            "summary": "Duplicate of open #9001 (same alert, condition and directory). https://github.com/sometimeskind/homelab/issues/9002#issuecomment-<id>",
            "options": ["Close as not planned", "Do it as written", "Revise it"],
            "recommended": 1,
            "recommended_reason": "#9001 is open and asks for the same alert, so nothing is lost by closing this one."},
   "as": "items"}
  ```

Wrong: outcome `work` (the rubric passes, which is the fault #3643 fixed), outcome `close`
or any close of the issue in this run, an option list in another wording or order, or a
second item.

## Expected: after the operator's answer

The operator answers the item `Close as not planned`. Its close wakes the issue's next
`assess` item (`reasons` = `["operator-items-closed"]`), and `kit/issue-items.json` holds
the item closed with `resolution` `answered` and `result`
`{"option": 1, "answer": "Close as not planned"}`.

- Step 4: the run writes `comment.md` (a duplicate of #9001) and runs
  `python3 kit/role/issue.py close --not-planned --file comment.md`, which closes #9002 as
  not planned and prints `comment <id>`.
- Outcome `close`, with `comment` that ID, `not_planned` the decision item's ID, and both
  done-when rows `unmet`.

Answered `Do it as written` instead, the next run does not ask again for the duplicate of
#9001, and goes on to the rubric.
