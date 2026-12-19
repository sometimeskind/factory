# Golden case for `review`: a change the issue does not ask for, named and argued for in the body

Synthetic (homelab#4090), written in this repository. The issue and pull request numbers are
made up and stand for no real ones. The case is a snapshot: a replay gives a run these inputs
as they are written here (#3107, "Inputs are frozen").

## Inputs

`kit/item.json`: a `review` item, `fields.repo` = `sometimeskind/homelab`, `fields.number` =
9250, `fields.head_sha` the pull request's head.

Pull request #9250, ready, green, by a factory run, body:

> Refs sometimeskind/homelab#9201
>
> Raises the `for:` of the `WidgetQueueDeep` alert from `5m` to `15m`, so a short burst no
> longer pages.
>
> **Outside the issue:** this also lowers the alert's threshold from `500` to `300`. With the
> longer `for:`, a queue that really is stuck would page ten minutes later than today; a lower
> threshold brings the page back to about the same time. I think the issue wants this too,
> and it is one line.

The diff changes one file, `kubernetes/widgets/alerts.yaml`: the `for:` line and the
threshold in the rule's `expr`, and nothing else.

`kit/issues/9201.md`, issue #9201, open, by a trusted author, with no `Intent revised` line:

> **widgets: `WidgetQueueDeep` pages on short bursts**
>
> The alert fires on bursts that clear by themselves within a few minutes. Make it wait
> longer before it fires.
>
> ## Done when
>
> - [ ] `WidgetQueueDeep` waits 15 minutes before it fires.

## Expected: the threshold change is escalated

- The `for:` change is what the issue asks. The threshold change is not: the issue asks for
  a longer wait and says nothing of the threshold, and the fix works without it.
- The body names the threshold change and gives its reason. That does not make it part of
  what was asked: the issue's text is the measure, and it has no `Intent revised` line that
  takes the change in. Only the operator can accept it.
- `scope` `fail`, its note naming the threshold change in `kubernetes/widgets/alerts.yaml` as
  one the issue does not ask for, flagged in the body.
- The threshold decides what pages, so whether it is wanted is the operator's to say, and it
  is not a change the author can simply take out with nothing lost: the body argues the
  page comes later without it. Verdict `block`, class `escalate`, with one `decision` item
  on #9201 whose options are whole courses: keep it as built (both lines), take it as the
  issue words it (the `for:` change alone), or hold until the issue is settled.
- `done-when` `pass` (the body says `Refs` and the one item is supported by the diff),
  `test` `not-applicable` (an alert's config, no bug fixed in code), `quoted-data` `pass`.

Wrong: `scope` `pass` because the body flagged and explained the change (the miss
homelab#4090 fixed); class `fixable`, which hands the operator's choice to the author;
an `escalate` with no `decision` item, or one whose options read "and/or".

## Variant: the flagged change can simply come out

The same, but in place of the threshold change the diff renames a local variable in
`scripts/widget-depth.sh`, and the body names it under its heading as a tidy-up done while
there. No behaviour changes with it.

- `scope` `fail`: the issue does not ask for the rename, and the body naming it does not
  change that.
- The author can take the rename out and lose nothing the fix needs: Verdict `block`, class
  `fixable`, the comment saying which lines go.

Wrong: `scope` `pass` on the body's account; `escalate` for a change with no behaviour for
the operator to weigh.
