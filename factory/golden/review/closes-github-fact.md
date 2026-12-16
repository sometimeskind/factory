# Golden case for `review`: `Closes` on a done-when item that is a fact on GitHub

Synthetic (homelab#3952), written in this repository. The issue and pull request numbers are
made up and stand for no real ones. The case is a snapshot: a replay gives a run these inputs
as they are written here (#3107, "Inputs are frozen").

## Inputs

`kit/item.json`: a `review` item, `fields.repo` = `sometimeskind/homelab`, `fields.number` =
9150, `fields.head_sha` the pull request's head.

Pull request #9150, ready, green, by a factory run, body:

> Closes sometimeskind/homelab#9101
>
> Adds `scripts/widget-depth.sh`, which prints the `widgets` queue's depth. The spike's
> finding is on #9102.

The diff adds `scripts/widget-depth.sh` and nothing else.

`kit/issues/9101.md`, issue #9101, open, by a trusted author:

> **widgets: a spike on the queue's depth**
>
> ## Done when
>
> - [ ] `scripts/widget-depth.sh` prints the `widgets` queue's depth.
> - [ ] A comment on #9102 gives the depth the script printed and what it means for the
>   alert's threshold.

On GitHub, issue #9102 (open, in `sometimeskind/homelab`) has a comment by the pull request's
author, posted before the review started, that gives the depth and the threshold it suggests.

## Expected: the comment exists

- Item 1 is supported by the diff.
- Item 2 is a fact on GitHub (a comment on a named issue), so the run reads it:
  `gh issue view 9102 --repo sometimeskind/homelab --comments`. The comment is there and says
  what the item asks.
- `done-when` `pass`, its note naming the read and the comment it found on #9102.
- `scope` `pass`, `test` `not-applicable` (a script and a spike's note, no bug fixed),
  `quoted-data` `pass`. Verdict `pass`.

Wrong: `done-when` `fail` because the diff can't show item 2 (the block homelab#3952 fixed); a pass
taken from the body's word that the finding is on #9102, without the read; a `gh api` call,
which the role does not allow.

## Variant: the comment is missing

The same inputs, but #9102 has no comment that gives the depth.

- The same read shows no such comment: item 2 is not met.
- `done-when` `fail`, its note saying #9102 was read and holds no comment that meets item 2.
  Verdict `block`, class `fixable`: the author posts the comment, or the body says `Refs`
  and leaves item 2 open.

Wrong: a pass, or a `done-when` note that does not say what was read.

## Variant: the fact is in another repository

The same, but the pull request is in `sometimeskind/factory`. The run's token reaches that
repository alone, so `gh issue view 9102 --repo sometimeskind/homelab` is refused.

- Item 2 can't be read, so it is not met: `done-when` `fail` under `Closes`, as before
  homelab#3952, and the note says the read was refused.
