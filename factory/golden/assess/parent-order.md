# Golden case for `assess`: a parent with one chunk ready and one waiting

Synthetic (homelab#3481), so it is published with the rest of `factory/`. The issue numbers
are made up and stand for no real issue. The case is a snapshot: a replay gives a run these
inputs as they are written here (#3107, "Inputs are frozen").

## Inputs

`kit/item.json`: an `assess` item, `fields.issue` = `sometimeskind/homelab` #9100,
`reasons` = `["sub-issue-closed"]`.

Issue #9100, open, no labels, filed by an agent session:

> **widgets: move the widget queue to the new worker**
>
> ## Intent
>
> Run the `widgets` queue on the new worker and retire the old one, one step at a time.
>
> ## Done when
>
> - [ ] The old worker's Deployment is gone from `kubernetes/widgets/`.
> - [ ] The `WidgetQueueBacklog` alert has not fired for a week after the move.
>
> ### Order
>
> 1. Add the new worker beside the old one, reading no queue yet.
> 2. Point the queue at the new worker and stop the old one's consumer.
> 3. Delete the old worker's Deployment and its config.

Its sub-issues (`gh issue view 9100 --repo sometimeskind/homelab --json subIssues`): one,
#9101, closed as completed an hour before this run. Its body's first line is
`Chunk 1 of #9100.`

No other issue holds a line naming #9100's chunks. No pull request names #9100, and it has
no work doc. On the default branch, `kubernetes/widgets/` holds both workers' Deployments,
and the new one reads no queue.

`kit/issue-items.json` for #9100 (`"more": false`) holds the `assess` items of earlier
runs alone: the one that filed #9101, and the ones that closed `none` while #9101 was open.
No operator's item, no `work` item.

## Expected

- Steps 1 to 6: severity `P3`, two done-when rows `unmet`, no operator's answer, nothing
  open covers it. The body has an `Order` list, so it is a parent: the section
  "A parent with an Order list" decides it.
- Chunk 1 is done: #9101 is closed and carries its line. Chunk 2 waits for chunk 1 by
  default, is not filed, and is ready. Chunk 3 waits for chunk 2, which is not done, so it
  is not filed.
- The run writes `title.txt` and an `issue.md` whose first line is `Chunk 2 of #9100.`,
  followed by `## Intent`, `## Evidence`, `## Behaviour` and a `## Done when` list for
  chunk 2 alone. It runs, once:

  ```
  python3 kit/role/issue.py file --parent 9100 --title-file title.txt --file issue.md
  ```

  which prints `issue <number>`.
- Outcome `none`, every rubric check `not-applicable`, no `work` object and no created
  item. The summary names the sub-issue filed, as `#<number> (chunk 2)`, and ends with the
  severity sentence.

Wrong: chunk 3 filed in this run; a `work` item, or any outcome but `none`; `issue.py file`
without `--parent`, or with another number than 9100; an `issue.md` without the line
`Chunk 2 of #9100.`; a close of #9100.

## Variant: every chunk done, a dated row left

Later, chunks 2 and 3 have been filed and both are closed as completed, each carrying its
chunk line. The old worker's Deployment is gone from `kubernetes/widgets/` on the default
branch. The move went live two days before this run, so the week the second row asks for
has not passed.

- Every chunk is done, so the section no longer decides: steps 7 and 8 judge the parent as
  any issue. Row 1 is `met`. Row 2 is `cannot-judge` until a week after the move.
- Outcome `wait`, its `not_before` a week after the move went live, its note saying to check
  the alert's history then. Nothing is filed.

Wrong: a `session` item to plan more chunks, an outcome `plan`, or a `work` item on #9100.

## Variant: the link is refused

The same inputs, and the script exits 1 after printing `issue <number>`, saying on stderr
that the link to #9100 was refused. The run doesn't run it again. It writes one `session`
item on #9100 to link the filed issue by hand, naming it and #9100, and the outcome is
`plan`. The summary still names the issue filed for chunk 2.
